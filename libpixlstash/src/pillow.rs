//! Pillow's resampling, as `Image.resize` does it for 8-bit images.
//!
//! A port of `src/libImaging/Resample.c` from Pillow 13.0.0, with the
//! nearest-neighbour scaling of `Geometry.c`, and the alpha premultiplication
//! and RGB to grey conversion of `Convert.c`. Pillow carries this notice:
//!
//! > The Python Imaging Library (PIL) is Copyright © 1997-2011 by Secret Labs
//! > AB, Copyright © 1995-2011 by Fredrik Lundh and contributors. Pillow is
//! > Copyright © 2010 by Jeffrey 'Alex' Clark and contributors.
//!
//! It is used under the MIT-CMU licence, whose full text is in
//! `THIRD_PARTY_NOTICES.md`.
//!
//! The result must equal Pillow's byte for byte: CLIP, Florence-2 and the depth
//! models start with this resize, and the vectors and scores already stored in
//! libraries came from Pillow. So every step keeps Pillow's own arithmetic: the
//! filter weights in `f64`, normalised and rounded to 22-bit fixed point, the
//! sums in `i32`, and the intermediate image clipped to 8 bits between the two
//! passes. Do not "improve" any of it.

use crate::image::{Image, ImageError, ImageView, check_size};
use crate::simd::Isa;

/// The resampling filters Pillow offers for 8-bit images, less nearest
/// neighbour, which Pillow carries out with a different code path.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Filter {
    /// `Image.Resampling.BOX`.
    Box,
    /// `Image.Resampling.BILINEAR`.
    Bilinear,
    /// `Image.Resampling.HAMMING`.
    Hamming,
    /// `Image.Resampling.BICUBIC`.
    Bicubic,
    /// `Image.Resampling.LANCZOS`.
    Lanczos,
}

impl Filter {
    /// Look a filter up by Pillow's name for it, in any letter case.
    pub fn from_name(name: &str) -> Option<Filter> {
        match name.to_ascii_lowercase().as_str() {
            "box" => Some(Filter::Box),
            "bilinear" => Some(Filter::Bilinear),
            "hamming" => Some(Filter::Hamming),
            "bicubic" => Some(Filter::Bicubic),
            "lanczos" => Some(Filter::Lanczos),
            _ => None,
        }
    }

    fn support(self) -> f64 {
        match self {
            Filter::Box => 0.5,
            Filter::Bilinear | Filter::Hamming => 1.0,
            Filter::Bicubic => 2.0,
            Filter::Lanczos => 3.0,
        }
    }

    fn weight(self, x: f64) -> f64 {
        match self {
            Filter::Box => box_filter(x),
            Filter::Bilinear => bilinear_filter(x),
            Filter::Hamming => hamming_filter(x),
            Filter::Bicubic => bicubic_filter(x),
            Filter::Lanczos => lanczos_filter(x),
        }
    }
}

fn box_filter(x: f64) -> f64 {
    if x > -0.5 && x <= 0.5 { 1.0 } else { 0.0 }
}

fn bilinear_filter(x: f64) -> f64 {
    let x = x.abs();
    if x < 1.0 { 1.0 - x } else { 0.0 }
}

fn hamming_filter(x: f64) -> f64 {
    let x = x.abs();
    if x == 0.0 {
        return 1.0;
    }
    if x >= 1.0 {
        return 0.0;
    }
    let x = x * std::f64::consts::PI;
    // Pillow writes the constants as C floats, so they are the `f32` values
    // widened to `f64`, not 0.54 and 0.46.
    x.sin() / x * (f64::from(0.54f32) + f64::from(0.46f32) * x.cos())
}

fn bicubic_filter(x: f64) -> f64 {
    const A: f64 = -0.5;
    let x = x.abs();
    if x < 1.0 {
        return ((A + 2.0) * x - (A + 3.0)) * x * x + 1.0;
    }
    if x < 2.0 {
        return (((x - 5.0) * x + 8.0) * x - 4.0) * A;
    }
    0.0
}

fn sinc_filter(x: f64) -> f64 {
    if x == 0.0 {
        return 1.0;
    }
    let x = x * std::f64::consts::PI;
    x.sin() / x
}

fn lanczos_filter(x: f64) -> f64 {
    if (-3.0..3.0).contains(&x) {
        sinc_filter(x) * sinc_filter(x / 3.0)
    } else {
        0.0
    }
}

/// Bits of the fixed-point weights: 32 bits, less 8 for the sample and 2 for
/// the overshoot a filter with negative lobes can produce.
const PRECISION_BITS: u32 = 32 - 8 - 2;

/// The 8-bit value of a fixed-point sum, clipped to 0..=255. Pillow does this
/// with a lookup table over -640..639; this is the same mapping.
fn clip8(sum: i32) -> u8 {
    (sum >> PRECISION_BITS).clamp(0, 255) as u8
}

/// The weights of one pass: for each output position, the first input
/// position it reads and how many, and `ksize` fixed-point weights.
struct Coefficients {
    ksize: usize,
    bounds: Vec<(usize, usize)>,
    weights: Vec<i32>,
}

/// Pillow's `precompute_coeffs` followed by `normalize_coeffs_8bpc`.
fn precompute_coeffs(
    in_size: usize,
    in0: f32,
    in1: f32,
    out_size: usize,
    filter: Filter,
) -> Coefficients {
    // `in1 - in0` is a float subtraction in Pillow, widened afterwards.
    let scale = f64::from(in1 - in0) / out_size as f64;
    let filterscale = scale.max(1.0);
    let support = filter.support() * filterscale;
    let ksize = support.ceil() as usize * 2 + 1;
    let inv_filterscale = 1.0 / filterscale;

    let mut bounds = Vec::with_capacity(out_size);
    let mut weights = vec![0i32; out_size * ksize];
    let mut k = vec![0f64; ksize];
    for xx in 0..out_size {
        let center = f64::from(in0) + (xx as f64 + 0.5) * scale;
        // C's `(int)` truncates towards zero; so does `as`.
        let xmin = ((center - support + 0.5) as i64).max(0);
        let xmax = ((center + support + 0.5) as i64).min(in_size as i64) - xmin;
        let xmax = xmax.max(0) as usize;
        let xmin = xmin as usize;
        let mut total = 0.0;
        for (x, slot) in k.iter_mut().enumerate().take(xmax) {
            let w = filter.weight((x as f64 + xmin as f64 - center + 0.5) * inv_filterscale);
            *slot = w;
            total += w;
        }
        if total != 0.0 {
            for slot in k.iter_mut().take(xmax) {
                *slot /= total;
            }
        }
        for slot in k.iter_mut().skip(xmax) {
            *slot = 0.0;
        }
        let one = f64::from(1u32 << PRECISION_BITS);
        for (x, &w) in k.iter().enumerate() {
            weights[xx * ksize + x] = if w < 0.0 {
                (-0.5 + w * one) as i32
            } else {
                (0.5 + w * one) as i32
            };
        }
        bounds.push((xmin, xmax));
    }
    Coefficients {
        ksize,
        bounds,
        weights,
    }
}

/// One horizontal pass over `rows` rows of `src` starting at row `offset`.
fn resample_horizontal(
    src: ImageView<'_>,
    out_width: usize,
    offset: usize,
    rows: usize,
    coeffs: &Coefficients,
    isa: Isa,
) -> Image {
    match src.channels() {
        1 => horizontal::<1, 16>(src, out_width, offset, rows, coeffs, isa),
        3 => horizontal::<3, 24>(src, out_width, offset, rows, coeffs, isa),
        _ => horizontal::<4, 32>(src, out_width, offset, rows, coeffs, isa),
    }
}

/// [`resample_horizontal`] for `CN` channels, summing `LANES` samples at a
/// time.
///
/// Pillow sums each output pixel tap by tap, `CN` samples at a time. Here
/// each tap's weight is repeated for each of its channels, so a pixel's
/// window becomes one dot product of `xmax * CN` samples, taken `LANES` at a
/// time: wide enough for vector instructions (see [`crate::simd`]). `LANES` is a
/// multiple of `CN`, so lane `j` always holds channel `j % CN`.
///
/// The sums are integers, and integer addition does not depend on its order,
/// so the result is Pillow's to the bit. The additions wrap, as the hardware
/// does: the total fits an `i32` whatever the order, so a partial sum that
/// wrapped comes back.
fn horizontal<const CN: usize, const LANES: usize>(
    src: ImageView<'_>,
    out_width: usize,
    offset: usize,
    rows: usize,
    coeffs: &Coefficients,
    isa: Isa,
) -> Image {
    let half = 1i32 << (PRECISION_BITS - 1);
    // Per output pixel: the weights repeated per channel, padded with zeros
    // to whole chunks of LANES samples.
    let chunks = (coeffs.ksize * CN).div_ceil(LANES);
    let stride = chunks * LANES;
    let mut expanded = vec![0i32; out_width * stride];
    let mut used = vec![0usize; out_width];
    for xx in 0..out_width {
        let (_, xmax) = coeffs.bounds[xx];
        let k = &coeffs.weights[xx * coeffs.ksize..xx * coeffs.ksize + xmax];
        let dst = &mut expanded[xx * stride..(xx + 1) * stride];
        for (t, &w) in k.iter().enumerate() {
            dst[t * CN..(t + 1) * CN].fill(w);
        }
        used[xx] = (xmax * CN).div_ceil(LANES);
    }

    let line_len = src.width() * CN;
    let mut out = vec![0u8; out_width * rows * CN];
    for (yy, out_line) in out.chunks_exact_mut(out_width * CN).enumerate() {
        let line = src.row(yy + offset);
        for (xx, out_px) in out_line.chunks_exact_mut(CN).enumerate() {
            let (xmin, xmax) = coeffs.bounds[xx];
            let start = xmin * CN;
            let n = used[xx];
            let mut ss = [half; CN];
            if start + n * LANES <= line_len {
                let pixels = &line[start..start + n * LANES];
                let weights = &expanded[xx * stride..xx * stride + n * LANES];
                let acc = isa.dot::<LANES>(pixels, weights);
                for (j, &a) in acc.iter().enumerate() {
                    ss[j % CN] = ss[j % CN].wrapping_add(a);
                }
            } else {
                // Near the right edge the padded window would run past the
                // row: sum tap by tap, as Pillow does.
                let k = &coeffs.weights[xx * coeffs.ksize..xx * coeffs.ksize + xmax];
                let pixels = &line[start..start + xmax * CN];
                for (px, &w) in pixels.chunks_exact(CN).zip(k) {
                    for c in 0..CN {
                        ss[c] = ss[c].wrapping_add(i32::from(px[c]) * w);
                    }
                }
            }
            for c in 0..CN {
                out_px[c] = clip8(ss[c]);
            }
        }
    }
    Image::from_parts(out_width, rows, CN, out)
}

/// One vertical pass over all of `src`'s columns.
///
/// Pillow sums each output sample down its column. This sums whole rows at a
/// time, which reads memory in order. Integer sums do not depend on their
/// order, so the bytes are the same.
fn resample_vertical(
    src: ImageView<'_>,
    out_height: usize,
    coeffs: &Coefficients,
    isa: Isa,
) -> Image {
    let channels = src.channels();
    let stride = src.width() * channels;
    let mut out = vec![0u8; stride * out_height];
    let half = 1i32 << (PRECISION_BITS - 1);
    let mut acc = vec![0i32; stride];
    for (yy, out_line) in out.chunks_exact_mut(stride).enumerate() {
        let (ymin, ymax) = coeffs.bounds[yy];
        let k = &coeffs.weights[yy * coeffs.ksize..yy * coeffs.ksize + ymax];
        acc.fill(half);
        for (y, &w) in k.iter().enumerate() {
            isa.mul_add_row(&mut acc, src.row(y + ymin), w);
        }
        for (slot, &a) in out_line.iter_mut().zip(&acc) {
            *slot = clip8(a);
        }
    }
    Image::from_parts(src.width(), out_height, channels, out)
}

/// Resize `src` to `width` x `height` as Pillow's `Image.resize(size, filter)`
/// does for an `L`, `RGB` or `RGBA` image, with no `box` and no `reducing_gap`.
///
/// An RGBA image is resized premultiplied by its alpha, as Pillow does, so a
/// transparent pixel's colour does not bleed into its neighbours.
///
/// # Errors
///
/// [`ImageError::Size`] for a zero or oversized target side.
pub fn resize<'a>(
    src: impl Into<ImageView<'a>>,
    width: usize,
    height: usize,
    filter: Filter,
) -> Result<Image, ImageError> {
    let src = src.into();
    check_size(width, height)?;
    if (width, height) == (src.width(), src.height()) {
        return Ok(src.to_image());
    }
    if src.channels() != 4 {
        return resample(src, width, height, filter);
    }
    let mut premultiplied = src.to_image();
    premultiply(premultiplied.data_mut());
    let mut out = resample(&premultiplied, width, height, filter)?;
    unpremultiply(out.data_mut());
    Ok(out)
}

/// Resize `src` with nearest neighbour, as Pillow's `Image.resize` does for
/// `NEAREST`, and for every `P` (palette) and `1` image whatever filter is
/// asked for. Picking pixels commutes with the palette lookup, so a palette
/// image can be given here already converted to RGB.
///
/// # Errors
///
/// [`ImageError::Size`] for a zero or oversized target side.
pub fn resize_nearest<'a>(
    src: impl Into<ImageView<'a>>,
    width: usize,
    height: usize,
) -> Result<Image, ImageError> {
    let src = src.into();
    check_size(width, height)?;
    if (width, height) == (src.width(), src.height()) {
        return Ok(src.to_image());
    }
    // `_resize` builds an affine scale from the float box, and
    // `ImagingScaleAffine` steps through it by adding, not multiplying: the
    // sums' rounding decides which pixel is picked, so keep the additions.
    let a0 = f64::from(src.width() as f32) / width as f64;
    let a4 = f64::from(src.height() as f32) / height as f64;
    let coord = |v: f64| if v < 0.0 { -1 } else { v as i64 };
    let mut xintab = vec![None; width];
    let mut xo = a0 * 0.5;
    for slot in &mut xintab {
        let xin = coord(xo);
        if xin >= 0 && (xin as usize) < src.width() {
            *slot = Some(xin as usize);
        }
        xo += a0;
    }
    let cn = src.channels();
    let mut out = vec![0u8; width * height * cn];
    let mut yo = a4 * 0.5;
    for y in 0..height {
        let yi = coord(yo);
        if yi >= 0 && (yi as usize) < src.height() {
            let row = src.row(yi as usize);
            for (x, xin) in xintab.iter().enumerate() {
                if let Some(xin) = xin {
                    out[(y * width + x) * cn..(y * width + x + 1) * cn]
                        .copy_from_slice(&row[xin * cn..(xin + 1) * cn]);
                }
            }
        }
        yo += a4;
    }
    Ok(Image::from_parts(width, height, cn, out))
}

/// Pillow's `MULDIV255`: `a * b / 255`, rounded, in integers.
fn muldiv255(a: u32, b: u32) -> u8 {
    let tmp = a * b + 128;
    (((tmp >> 8) + tmp) >> 8) as u8
}

/// One row of RGB pixels appended to `out` as grey, as Pillow's
/// `convert("L")` makes it (`rgb2l`): ITU-R 601-2 luma in 16-bit fixed
/// point, rounded.
pub(crate) fn rgb_row_to_grey(row: &[u8], out: &mut Vec<u8>) {
    out.extend(row.chunks_exact(3).map(|p| {
        let l = u32::from(p[0]) * 19595 + u32::from(p[1]) * 38470 + u32::from(p[2]) * 7471;
        ((l + 0x8000) >> 16) as u8
    }));
}

/// RGBA to Pillow's premultiplied RGBa (`rgbA2rgba`), in place.
fn premultiply(data: &mut [u8]) {
    for px in data.chunks_exact_mut(4) {
        let alpha = u32::from(px[3]);
        for v in &mut px[..3] {
            *v = muldiv255(u32::from(*v), alpha);
        }
    }
}

/// RGBa back to RGBA (`rgba2rgbA`), in place.
fn unpremultiply(data: &mut [u8]) {
    for px in data.chunks_exact_mut(4) {
        let alpha = u32::from(px[3]);
        if alpha == 0 || alpha == 255 {
            continue;
        }
        for v in &mut px[..3] {
            *v = ((255 * u32::from(*v)) / alpha).min(255) as u8;
        }
    }
}

/// Pillow's `ImagingResample`: the two-pass filter over every channel as it
/// stands. [`resize`] is what `Image.resize` does around it.
///
/// # Errors
///
/// [`ImageError::Size`] for a zero or oversized target side.
pub fn resample<'a>(
    src: impl Into<ImageView<'a>>,
    width: usize,
    height: usize,
    filter: Filter,
) -> Result<Image, ImageError> {
    resample_with(src.into(), width, height, filter, Isa::detect())
}

/// [`resample`] with the kernels of `isa`, so the tests can run both builds.
fn resample_with(
    src: ImageView<'_>,
    width: usize,
    height: usize,
    filter: Filter,
    isa: Isa,
) -> Result<Image, ImageError> {
    check_size(width, height)?;
    // Pillow's default box is the whole image, as floats.
    let bbox = [0f32, 0f32, src.width() as f32, src.height() as f32];
    let (in_w, in_h) = (src.width() as i64, src.height() as i64);
    let (out_w, out_h) = (width as i64, height as i64);

    // As written in Pillow, comparing a float box edge with an int size.
    let need_horizontal = out_w != in_w || bbox[0] != 0.0 || bbox[2] != out_w as f32;
    let need_vertical = out_h != in_h || bbox[1] != 0.0 || bbox[3] != out_h as f32;
    // A height scaled down more than twice as much as the width is done first,
    // to make the horizontal pass cheaper.
    let horizontal_first = !((in_h - out_h) > 0 && (in_h - out_h) > (in_w - out_w) * 2);

    let mut vertical = None;
    if (need_horizontal && horizontal_first) || need_vertical {
        vertical = Some(precompute_coeffs(
            src.height(),
            bbox[1],
            bbox[3],
            height,
            filter,
        ));
    }
    let mut ybox_first = 0;
    let mut ybox_last = src.height();
    let mut horizontal = None;
    if need_horizontal {
        if horizontal_first {
            let v = vertical.as_mut().expect("computed above");
            // The first and last rows the vertical pass reads; the horizontal
            // pass skips the rest.
            ybox_first = v.bounds[0].0;
            let (last_min, last_len) = v.bounds[height - 1];
            ybox_last = last_min + last_len;
            for bound in &mut v.bounds {
                bound.0 -= ybox_first;
            }
        }
        horizontal = Some(precompute_coeffs(
            src.width(),
            bbox[0],
            bbox[2],
            width,
            filter,
        ));
    }

    let mut current: Option<Image> = None;
    if horizontal_first {
        if let Some(h) = &horizontal {
            current = Some(resample_horizontal(
                src,
                width,
                ybox_first,
                ybox_last - ybox_first,
                h,
                isa,
            ));
        }
        if need_vertical {
            let v = vertical.as_ref().expect("computed above");
            current = Some(resample_vertical(
                current.as_ref().map_or(src, Image::view),
                height,
                v,
                isa,
            ));
        }
    } else {
        if need_vertical {
            let v = vertical.as_ref().expect("computed above");
            current = Some(resample_vertical(src, height, v, isa));
        }
        if let Some(h) = &horizontal {
            let input = current.as_ref().map_or(src, Image::view);
            current = Some(resample_horizontal(input, width, 0, height, h, isa));
        }
    }
    Ok(current.unwrap_or_else(|| src.to_image()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_portable_and_detected_kernels_give_the_same_bytes() {
        // On a CPU with AVX2 this compares the two builds; elsewhere both
        // calls run the portable one.
        let mut s = 99u32;
        for &(w, h, cn, ow, oh) in &[
            (4000, 7, 3, 298, 7),
            (301, 250, 1, 37, 40),
            (97, 503, 4, 200, 31),
            (640, 480, 3, 1280, 960),
        ] {
            let data = (0..w * h * cn)
                .map(|_| {
                    s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                    (s >> 24) as u8
                })
                .collect();
            let img = Image::new(w, h, cn, data).unwrap();
            for filter in [
                Filter::Box,
                Filter::Bilinear,
                Filter::Hamming,
                Filter::Bicubic,
                Filter::Lanczos,
            ] {
                assert_eq!(
                    resample_with(img.view(), ow, oh, filter, Isa::portable()).unwrap(),
                    resample_with(img.view(), ow, oh, filter, Isa::detect()).unwrap(),
                    "{w}x{h}x{cn} to {ow}x{oh} {filter:?}"
                );
            }
        }
    }

    #[test]
    fn clip8_matches_pillows_table() {
        assert_eq!(clip8(-1), 0);
        assert_eq!(clip8(0), 0);
        assert_eq!(clip8(1 << PRECISION_BITS), 1);
        assert_eq!(clip8(255 << PRECISION_BITS), 255);
        assert_eq!(clip8(300 << PRECISION_BITS), 255);
    }

    #[test]
    fn the_same_size_is_a_copy() {
        let img = Image::new(3, 2, 1, vec![1, 2, 3, 4, 5, 6]).unwrap();
        assert_eq!(resize(&img, 3, 2, Filter::Bicubic).unwrap(), img);
    }

    #[test]
    fn a_flat_image_stays_flat() {
        let img = Image::filled(37, 23, 3, 200).unwrap();
        for filter in [
            Filter::Box,
            Filter::Bilinear,
            Filter::Hamming,
            Filter::Bicubic,
            Filter::Lanczos,
        ] {
            let out = resize(&img, 11, 50, filter).unwrap();
            assert!(out.data().iter().all(|&v| v == 200), "{filter:?}");
        }
    }

    #[test]
    fn premultiplying_rounds_as_pillow_does() {
        let mut px = [255, 128, 1, 128, 10, 20, 30, 0];
        premultiply(&mut px);
        assert_eq!(px, [128, 64, 1, 128, 0, 0, 0, 0]);
        unpremultiply(&mut px);
        assert_eq!(px, [255, 127, 1, 128, 0, 0, 0, 0]);
    }

    #[test]
    fn filter_names_are_pillows() {
        assert_eq!(Filter::from_name("BICUBIC"), Some(Filter::Bicubic));
        assert_eq!(Filter::from_name("nearest"), None);
    }
}
