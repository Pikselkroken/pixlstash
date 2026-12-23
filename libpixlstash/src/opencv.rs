//! OpenCV's `cv2.resize(..., interpolation=cv2.INTER_AREA)` for 8-bit images.
//!
//! A port of `modules/imgproc/src/resize.cpp` from OpenCV 5.1.0, which carries
//! this notice:
//!
//! > Copyright (C) 2000-2008, 2017, Intel Corporation, all rights reserved.
//! > Copyright (C) 2009, Willow Garage Inc., all rights reserved.
//! > Copyright (C) 2014-2015, Itseez Inc., all rights reserved.
//! > Third party copyrights are property of their respective owners.
//!
//! It is used under that file's licence and OpenCV's Apache-2.0 licence; both
//! texts are in `THIRD_PARTY_NOTICES.md`.
//!
//! WD14 starts with this resize, and the tags already stored came from OpenCV.
//! So the result must equal OpenCV's byte for byte, and each of OpenCV's three
//! paths is kept with its own arithmetic:
//!
//! - a whole-number shrink in both directions averages blocks in integers;
//! - any other shrink weights source pixels by their overlap, in `f32`;
//! - an enlargement in either direction falls back to OpenCV's fixed-point
//!   linear interpolation, with the area variant of its weights.
//!
//! OpenCV's SIMD and IPP code give the same bytes as its plain C++ for these
//! paths on x86-64 (checked against `cv2` with both switched off), so the
//! plain C++ is what is ported. On aarch64 the float path's two weighted sums
//! are fused multiply-adds in OpenCV's build (its NEON `v_fma`, and the
//! compilers' default contraction of `a * b + c`), so [`madd`] fuses them
//! there too.

use crate::image::{Image, ImageError, ImageView, Rows, check_size};

/// OpenCV's `cvRound` for a `double` or `float`: round half to even, as the
/// SSE conversion it compiles to does.
fn cv_round(v: f64) -> i64 {
    v.round_ties_even() as i64
}

/// OpenCV's `cvFloor`.
fn cv_floor(v: f64) -> i64 {
    v.floor() as i64
}

/// OpenCV's `cvCeil`.
fn cv_ceil(v: f64) -> i64 {
    v.ceil() as i64
}

/// `a * b + c` as OpenCV's build computes it in the float area resize: one
/// fused multiply-add on aarch64, a rounded product and then a sum elsewhere.
#[inline(always)]
fn madd(a: f32, b: f32, c: f32) -> f32 {
    #[cfg(target_arch = "aarch64")]
    {
        a.mul_add(b, c)
    }
    #[cfg(not(target_arch = "aarch64"))]
    {
        a * b + c
    }
}

/// `saturate_cast<uchar>(float)`: round half to even, then clip.
fn saturate_u8(v: f32) -> u8 {
    if v.is_nan() {
        // cvRound gives INT_MIN for NaN, which saturates to 0.
        return 0;
    }
    cv_round(f64::from(v)).clamp(0, 255) as u8
}

/// `saturate_cast<short>(float)`.
fn saturate_i16(v: f32) -> i16 {
    cv_round(f64::from(v)).clamp(i64::from(i16::MIN), i64::from(i16::MAX)) as i16
}

/// Resize `src` to `width` x `height` as `cv2.resize` with `INTER_AREA` does.
///
/// # Errors
///
/// [`ImageError::Size`] for a zero or oversized target side.
pub fn resize_area<'a>(
    src: impl Into<ImageView<'a>>,
    width: usize,
    height: usize,
) -> Result<Image, ImageError> {
    let src = src.into();
    if (width, height) == (src.width(), src.height()) {
        check_size(width, height)?;
        return Ok(src.to_image());
    }
    resize_area_rows(&src, width, height)
}

/// [`resize_area`] for a source read row by row, which need never exist
/// whole.
pub(crate) fn resize_area_rows<R: Rows>(
    src: &R,
    width: usize,
    height: usize,
) -> Result<Image, ImageError> {
    check_size(width, height)?;
    let (sw, sh) = (src.width(), src.height());
    if (width, height) == (sw, sh) {
        let mut out = Vec::with_capacity(sw * sh * src.channels());
        let mut scratch = Vec::new();
        for y in 0..sh {
            out.extend_from_slice(src.row(y, &mut scratch));
        }
        return Ok(Image::from_parts(sw, sh, src.channels(), out));
    }
    // cv::resize hands hal::resize these, and hal::resize recomputes the
    // destination size from them.
    let inv_scale_x = width as f64 / sw as f64;
    let inv_scale_y = height as f64 / sh as f64;
    debug_assert_eq!(cv_round(sw as f64 * inv_scale_x), width as i64);
    debug_assert_eq!(cv_round(sh as f64 * inv_scale_y), height as i64);

    let scale_x = 1.0 / inv_scale_x;
    let scale_y = 1.0 / inv_scale_y;
    let iscale_x = cv_round(scale_x);
    let iscale_y = cv_round(scale_y);
    let is_area_fast = (scale_x - iscale_x as f64).abs() < f64::EPSILON
        && (scale_y - iscale_y as f64).abs() < f64::EPSILON;

    if scale_x >= 1.0 && scale_y >= 1.0 {
        if is_area_fast {
            return Ok(area_fast(
                src,
                width,
                height,
                iscale_x as usize,
                iscale_y as usize,
            ));
        }
        return Ok(area(src, width, height, scale_x, scale_y));
    }
    Ok(linear_area_mode(
        src,
        width,
        height,
        scale_x,
        scale_y,
        inv_scale_x,
        inv_scale_y,
    ))
}

/// `resizeAreaFast_<uchar, int>`: the source is shrunk by whole numbers.
///
/// Its sums are integers, so the order of the additions does not matter.
fn area_fast<R: Rows>(
    src: &R,
    width: usize,
    height: usize,
    scale_x: usize,
    scale_y: usize,
) -> Image {
    let cn = src.channels();
    let (sw, sh) = (src.width() * cn, src.height());
    let area = scale_x * scale_y;
    let scale = 1.0f32 / area as f32;
    let dwidth1 = (src.width() / scale_x) * cn;
    let dw = width * cn;
    let xofs: Vec<usize> = (0..dw).map(|i| scale_x * (i / cn) * cn + i % cn).collect();
    // OpenCV's vector op: 2 x 2 blocks of 1, 3 or 4 channels, with rounding.
    let fast_mode = scale_x == 2 && scale_y == 2 && (cn == 1 || cn == 3 || cn == 4);

    let mut scratch = vec![Vec::new(); scale_y];
    let mut out = vec![0u8; dw * height];
    for dy in 0..height {
        let d = &mut out[dy * dw..(dy + 1) * dw];
        let sy0 = dy * scale_y;
        if sy0 >= sh {
            continue; // the row stays 0
        }
        // The block's rows; fewer at the bottom edge.
        let rows: Vec<&[u8]> = scratch
            .iter_mut()
            .take(scale_y.min(sh - sy0))
            .enumerate()
            .map(|(i, s)| src.row(sy0 + i, s))
            .collect();
        let w = if sy0 + scale_y <= sh { dwidth1 } else { 0 };
        let mut dx = 0;
        if fast_mode && w > 0 {
            let (r0, r1) = (rows[0], rows[1]);
            while dx < w {
                let index = (dx / cn) * cn * 2 + dx % cn;
                let s = u32::from(r0[index])
                    + u32::from(r0[index + cn])
                    + u32::from(r1[index])
                    + u32::from(r1[index + cn]);
                d[dx] = ((s + 2) >> 2) as u8;
                dx += 1;
            }
        }
        while dx < w {
            let base = xofs[dx];
            let mut sum = 0i32;
            for row in &rows {
                for sx in 0..scale_x {
                    sum += i32::from(row[base + sx * cn]);
                }
            }
            d[dx] = saturate_u8(sum as f32 * scale);
            dx += 1;
        }
        while dx < dw {
            // The partial blocks at the right and bottom edges.
            let sx0 = xofs[dx];
            let mut sum = 0i32;
            let mut count = 0i32;
            for row in &rows {
                let mut sx = 0;
                while sx < scale_x * cn {
                    if sx0 + sx >= sw {
                        break;
                    }
                    sum += i32::from(row[sx0 + sx]);
                    count += 1;
                    sx += cn;
                }
            }
            d[dx] = saturate_u8(sum as f32 / count as f32);
            dx += 1;
        }
    }
    Image::from_parts(width, height, cn, out)
}

/// One weight of the area tables: source sample `si` adds `alpha` of itself to
/// destination sample `di`.
#[derive(Clone, Copy)]
struct DecimateAlpha {
    si: usize,
    di: usize,
    alpha: f32,
}

/// `computeResizeAreaTab`: the overlap of each destination cell with the
/// source pixels under it.
fn area_table(ssize: usize, dsize: usize, cn: usize, scale: f64) -> Vec<DecimateAlpha> {
    let mut tab = Vec::with_capacity(ssize * 2);
    for dx in 0..dsize {
        let fsx1 = dx as f64 * scale;
        let fsx2 = fsx1 + scale;
        let cell_width = scale.min(ssize as f64 - fsx1);
        let mut sx1 = cv_ceil(fsx1);
        let mut sx2 = cv_floor(fsx2);
        sx2 = sx2.min(ssize as i64 - 1);
        sx1 = sx1.min(sx2);
        let mut emit = |si: i64, alpha: f32| {
            tab.push(DecimateAlpha {
                si: si as usize * cn,
                di: dx * cn,
                alpha,
            });
        };
        if sx1 as f64 - fsx1 > 1e-3 {
            emit(sx1 - 1, ((sx1 as f64 - fsx1) / cell_width) as f32);
        }
        for sx in sx1..sx2 {
            emit(sx, (1.0 / cell_width) as f32);
        }
        if fsx2 - sx2 as f64 > 1e-3 {
            emit(
                sx2,
                ((fsx2 - sx2 as f64).min(1.0).min(cell_width) / cell_width) as f32,
            );
        }
    }
    tab
}

/// `resizeArea_<uchar, float>`: any shrink that is not by whole numbers.
fn area<R: Rows>(src: &R, width: usize, height: usize, scale_x: f64, scale_y: f64) -> Image {
    let cn = src.channels();
    let dw = width * cn;
    let xtab = area_table(src.width(), width, cn, scale_x);
    let ytab = area_table(src.height(), height, 1, scale_y);
    let mut out = vec![0u8; dw * height];
    let mut buf = vec![0f32; dw];
    let mut sum = vec![0f32; dw];
    let store = |sum: &[f32], out: &mut [u8], dy: usize| {
        for (slot, &v) in out[dy * dw..(dy + 1) * dw].iter_mut().zip(sum) {
            *slot = saturate_u8(v);
        }
    };
    let mut scratch = Vec::new();
    let mut prev_dy = ytab[0].di;
    for entry in &ytab {
        let beta = entry.alpha;
        let row = src.row(entry.si, &mut scratch);
        buf.fill(0.0);
        match cn {
            1 => accumulate_row::<1>(row, &xtab, &mut buf),
            3 => accumulate_row::<3>(row, &xtab, &mut buf),
            _ => accumulate_row::<4>(row, &xtab, &mut buf),
        }
        if entry.di != prev_dy {
            store(&sum, &mut out, prev_dy);
            for (s, &b) in sum.iter_mut().zip(&buf) {
                *s = beta * b;
            }
            prev_dy = entry.di;
        } else {
            for (s, &b) in sum.iter_mut().zip(&buf) {
                *s = madd(beta, b, *s);
            }
        }
    }
    store(&sum, &mut out, prev_dy);
    Image::from_parts(width, height, cn, out)
}

/// Add one source row's weighted samples into `buf`, in the table's order.
/// Float sums depend on their order, so it is OpenCV's order exactly.
fn accumulate_row<const CN: usize>(row: &[u8], xtab: &[DecimateAlpha], buf: &mut [f32]) {
    for x in xtab {
        let src = &row[x.si..x.si + CN];
        let dst = &mut buf[x.di..x.di + CN];
        for c in 0..CN {
            dst[c] = madd(f32::from(src[c]), x.alpha, dst[c]);
        }
    }
}

/// Fixed-point weight scale of OpenCV's linear resize.
const COEF_BITS: u32 = 11;
const COEF_SCALE: i32 = 1 << COEF_BITS;

/// `INTER_AREA` when either side grows: OpenCV's fixed-point linear resize,
/// with the weights computed the area way.
fn linear_area_mode<R: Rows>(
    src: &R,
    width: usize,
    height: usize,
    scale_x: f64,
    scale_y: f64,
    inv_scale_x: f64,
    inv_scale_y: f64,
) -> Image {
    let cn = src.channels();
    let (sw, sh) = (src.width() as i64, src.height() as i64);
    let dw = width * cn;

    // Horizontal weights, one pair per destination sample.
    let mut xofs = vec![0usize; dw];
    let mut ialpha = vec![0i16; dw * 2];
    let mut xmax = width;
    for dx in 0..width {
        let mut sx = cv_floor(dx as f64 * scale_x);
        let mut fx = ((dx + 1) as f64 - (sx + 1) as f64 * inv_scale_x) as f32;
        fx = if fx <= 0.0 {
            0.0
        } else {
            fx - cv_floor(f64::from(fx)) as f32
        };
        if sx + 1 >= sw {
            xmax = xmax.min(dx);
            if sx >= sw - 1 {
                fx = 0.0;
                sx = sw - 1;
            }
        }
        let cbuf = [1.0f32 - fx, fx];
        for k in 0..cn {
            xofs[dx * cn + k] = sx as usize * cn + k;
        }
        for k in 0..2 * cn {
            ialpha[dx * cn * 2 + k] = saturate_i16(cbuf[k % 2] * COEF_SCALE as f32);
        }
    }
    let xmax = xmax * cn;

    // Vertical weights, one pair per destination row.
    let mut yofs = vec![0i64; height];
    let mut ibeta = vec![0i16; height * 2];
    for dy in 0..height {
        let sy = cv_floor(dy as f64 * scale_y);
        let mut fy = ((dy + 1) as f64 - (sy + 1) as f64 * inv_scale_y) as f32;
        fy = if fy <= 0.0 {
            0.0
        } else {
            fy - cv_floor(f64::from(fy)) as f32
        };
        yofs[dy] = sy;
        ibeta[dy * 2] = saturate_i16((1.0 - fy) * COEF_SCALE as f32);
        ibeta[dy * 2 + 1] = saturate_i16(fy * COEF_SCALE as f32);
    }

    // `HResizeLinear<uchar, int, short>` for one source row.
    let hresize = |row: &[u8]| -> Vec<i32> {
        let mut d = vec![0i32; dw];
        for dx in 0..dw {
            let sx = xofs[dx];
            d[dx] = if dx < xmax {
                i32::from(row[sx]) * i32::from(ialpha[dx * 2])
                    + i32::from(row[sx + cn]) * i32::from(ialpha[dx * 2 + 1])
            } else {
                i32::from(row[sx]) * COEF_SCALE
            };
        }
        d
    };
    // OpenCV's `clip`: below `a` gives `a`, from `b` on gives `b - 1`.
    let clip = |x: i64, a: i64, b: i64| {
        if x >= a {
            if x < b { x } else { b - 1 }
        } else {
            a
        }
    };

    let mut out = vec![0u8; dw * height];
    let mut scratch = Vec::new();
    for dy in 0..height {
        let sy0 = yofs[dy];
        let s0 = hresize(src.row(clip(sy0, 0, sh) as usize, &mut scratch));
        let s1 = hresize(src.row(clip(sy0 + 1, 0, sh) as usize, &mut scratch));
        let b0 = i32::from(ibeta[dy * 2]);
        let b1 = i32::from(ibeta[dy * 2 + 1]);
        // The `VResizeLinear` specialisation for 8 bits, which drops four bits
        // first so its SIMD and scalar code agree.
        for (x, slot) in out[dy * dw..(dy + 1) * dw].iter_mut().enumerate() {
            *slot = ((((b0 * (s0[x] >> 4)) >> 16) + ((b1 * (s1[x] >> 4)) >> 16) + 2) >> 2) as u8;
        }
    }
    Image::from_parts(width, height, cn, out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_two_by_two_block_rounds_half_up() {
        let img = Image::new(2, 2, 1, vec![0, 1, 1, 0]).unwrap();
        // (0 + 1 + 1 + 0 + 2) >> 2 = 1.
        assert_eq!(resize_area(&img, 1, 1).unwrap().data(), &[1]);
    }

    #[test]
    fn four_by_four_blocks_round_half_to_even() {
        // 8 / 16 = 0.5 rounds to 0, and 24 / 16 = 1.5 rounds to 2.
        for (sum, want) in [(8u8, 0u8), (24, 2)] {
            let mut data = vec![0u8; 16];
            data[5] = sum;
            let img = Image::new(4, 4, 1, data).unwrap();
            assert_eq!(
                resize_area(&img, 1, 1).unwrap().data(),
                &[want],
                "sum {sum}"
            );
        }
    }

    #[test]
    fn a_flat_image_stays_flat_whichever_path() {
        let img = Image::filled(40, 30, 3, 77).unwrap();
        for (w, h) in [(20, 15), (13, 7), (80, 60), (50, 10), (40, 30)] {
            let out = resize_area(&img, w, h).unwrap();
            assert!(out.data().iter().all(|&v| v == 77), "{w} x {h}");
        }
    }
}
