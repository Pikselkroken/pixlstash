//! The eight EXIF orientations, applied as Pillow's `ImageOps.exif_transpose`
//! applies them.

use crate::image::{Image, ImageError, ImageView};

/// Turn `src` upright for EXIF orientation `orientation` (1 to 8), as
/// `ImageOps.exif_transpose` does. Orientation 1 is a copy.
///
/// Pillow maps 2 to `FLIP_LEFT_RIGHT`, 3 to `ROTATE_180`, 4 to
/// `FLIP_TOP_BOTTOM`, 5 to `TRANSPOSE`, 6 to `ROTATE_270`, 7 to `TRANSVERSE`
/// and 8 to `ROTATE_90`. Its rotations are counter-clockwise.
///
/// # Errors
///
/// [`ImageError::Orientation`] for a value outside 1 to 8.
pub fn exif_transpose<'a>(
    src: impl Into<ImageView<'a>>,
    orientation: u16,
) -> Result<Image, ImageError> {
    exif_transpose_into(src, orientation, Vec::new())
}

/// [`exif_transpose`], writing into `out`, whose memory is reused. A caller
/// that reserved it with `try_reserve` gets an error, not an abort, when
/// there is no memory for the turned copy.
///
/// # Errors
///
/// [`ImageError::Orientation`] for a value outside 1 to 8.
pub fn exif_transpose_into<'a>(
    src: impl Into<ImageView<'a>>,
    orientation: u16,
    mut out: Vec<u8>,
) -> Result<Image, ImageError> {
    let src = src.into();
    let (w, h) = (src.width(), src.height());
    // For each orientation: the output size, and where output pixel (x, y)
    // comes from in the source.
    let swaps = matches!(orientation, 5..=8);
    let pick: fn(usize, usize, usize, usize) -> (usize, usize) = match orientation {
        1 => return Ok(src.to_image()),
        2 => |x, y, w, _h| (w - 1 - x, y),
        3 => |x, y, w, h| (w - 1 - x, h - 1 - y),
        4 => |x, y, _w, h| (x, h - 1 - y),
        5 => |x, y, _w, _h| (y, x),
        6 => |x, y, _w, h| (y, h - 1 - x),
        7 => |x, y, w, h| (w - 1 - y, h - 1 - x),
        8 => |x, y, w, _h| (w - 1 - y, x),
        other => return Err(ImageError::Orientation(other)),
    };
    let (out_w, out_h) = if swaps { (h, w) } else { (w, h) };
    let cn = src.channels();
    let data = src.data();
    out.clear();
    out.reserve_exact(out_w * out_h * cn);
    for y in 0..out_h {
        for x in 0..out_w {
            let (sx, sy) = pick(x, y, w, h);
            let at = (sy * w + sx) * cn;
            out.extend_from_slice(&data[at..at + cn]);
        }
    }
    Ok(Image::from_parts(out_w, out_h, cn, out))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A 3 x 2 grey image numbered 0 to 5 in reading order.
    fn numbered() -> Image {
        Image::new(3, 2, 1, (0..6).collect()).unwrap()
    }

    #[test]
    fn each_orientation_moves_the_corners_as_pillow_does() {
        // 0 1 2
        // 3 4 5
        let cases: [(u16, usize, &[u8]); 8] = [
            (1, 3, &[0, 1, 2, 3, 4, 5]),
            (2, 3, &[2, 1, 0, 5, 4, 3]),
            (3, 3, &[5, 4, 3, 2, 1, 0]),
            (4, 3, &[3, 4, 5, 0, 1, 2]),
            (5, 2, &[0, 3, 1, 4, 2, 5]),
            (6, 2, &[3, 0, 4, 1, 5, 2]),
            (7, 2, &[5, 2, 4, 1, 3, 0]),
            (8, 2, &[2, 5, 1, 4, 0, 3]),
        ];
        for (orientation, width, want) in cases {
            let out = exif_transpose(&numbered(), orientation).unwrap();
            assert_eq!(out.width(), width, "orientation {orientation}");
            assert_eq!(out.data(), want, "orientation {orientation}");
        }
    }

    #[test]
    fn an_unknown_orientation_is_refused() {
        assert_eq!(
            exif_transpose(&numbered(), 9),
            Err(ImageError::Orientation(9))
        );
        assert_eq!(
            exif_transpose(&numbered(), 0),
            Err(ImageError::Orientation(0))
        );
    }
}
