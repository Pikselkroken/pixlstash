//! A BMP file, as Pillow's `Image.open(path).convert("RGB")` gives it.
//!
//! This follows Pillow's `BmpImagePlugin.py`, with its raw and RLE decoders,
//! step by step, including where it reads a file differently from other
//! readers:
//!
//! - A palette whose entries are the grey ramp, entry `i` being `(i, i, i)`,
//!   or black and white for two colours, opens as grey (`L` or `1`), and the
//!   rows are then read as 8-bit or 1-bit samples whatever the file's depth.
//! - An index past the palette is black.
//! - A 32-bit picture's fourth byte is dropped unless bit fields say it is
//!   alpha, and `convert("RGB")` drops alpha too.
//! - 16-bit samples widen as `v * 255 / 31` (and `/ 63` for six bits).
//! - An 8-bit picture opened from a path is memory-mapped, and must hold all
//!   its rows with their padding; one that does not is read by the raw
//!   decoder, which does not need the last row's padding.
//! - The RLE decoder stops at the end of the data or an end-of-bitmap code;
//!   a picture it leaves short is refused.
//!
//! Only files that start with `BM` are read. Pillow also opens a bare DIB
//! header with no file header; the backend never sees one under a picture
//! extension.

use crate::Image;
use crate::decode::{DecodeError, large_decode, with_capacity};
use crate::image::check_size;

/// Whether `data` starts like a BMP.
pub fn sniff(data: &[u8]) -> bool {
    data.starts_with(b"BM")
}

fn corrupt(message: impl Into<String>) -> DecodeError {
    DecodeError::Corrupt(message.into())
}

fn truncated() -> DecodeError {
    corrupt("image file is truncated")
}

fn u16_at(data: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_le_bytes(data.get(at..at + 2)?.try_into().ok()?))
}

fn u32_at(data: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_le_bytes(data.get(at..at + 4)?.try_into().ok()?))
}

/// How a row's samples become RGB.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Layout {
    /// Palette indices of 1, 4 or 8 bits.
    Indexed(u8),
    /// Pillow's mode `1`: one bit a pixel, 0 or 255.
    Bilevel,
    /// Pillow's mode `L`: one byte a pixel.
    Grey,
    /// Three bytes from a pixel of `bytes`, at these places.
    Bytes { bytes: u8, r: u8, g: u8, b: u8 },
    /// 16 bits: 5-5-5 or 5-6-5.
    Packed16 { green_bits: u8 },
}

impl Layout {
    /// Bits a pixel takes in a row as Pillow's raw mode reads it.
    fn bits(self) -> usize {
        match self {
            Layout::Indexed(bits) => usize::from(bits),
            Layout::Bilevel => 1,
            Layout::Grey => 8,
            Layout::Bytes { bytes, .. } => usize::from(bytes) * 8,
            Layout::Packed16 { .. } => 16,
        }
    }
}

/// The 32-bit bit-field layouts Pillow reads, as (R, G, B, A) masks, and the
/// byte each colour is in.
const MASKS_32: [([u32; 4], [u8; 3]); 8] = [
    ([0xFF0000, 0xFF00, 0xFF, 0], [2, 1, 0]),
    ([0xFF000000, 0xFF0000, 0xFF00, 0], [3, 2, 1]),
    ([0xFF000000, 0xFF00, 0xFF, 0], [3, 1, 0]),
    ([0xFF000000, 0xFF0000, 0xFF00, 0xFF], [3, 2, 1]),
    ([0xFF, 0xFF00, 0xFF0000, 0xFF000000], [0, 1, 2]),
    ([0xFF0000, 0xFF00, 0xFF, 0xFF000000], [2, 1, 0]),
    ([0xFF000000, 0xFF00, 0xFF, 0xFF0000], [3, 1, 0]),
    ([0, 0, 0, 0], [2, 1, 0]),
];

const RAW: u32 = 0;
const RLE8: u32 = 1;
const RLE4: u32 = 2;
const BITFIELDS: u32 = 3;

/// Decode a BMP to RGB, as Pillow does.
///
/// # Errors
///
/// [`DecodeError::Format`] for anything but a BMP, [`DecodeError::Image`]
/// over the pixel limit, [`DecodeError::Corrupt`] for a damaged, truncated
/// or unsupported file, and [`DecodeError::OutOfMemory`].
pub fn decode(data: &[u8]) -> Result<Image, DecodeError> {
    if !sniff(data) {
        return Err(DecodeError::Format);
    }
    let offset = u32_at(data, 10).ok_or_else(truncated)? as usize;
    let header_size = u32_at(data, 14).ok_or_else(truncated)? as usize;
    // Pillow reads the rest of the header in one go and refuses it short.
    let header = header_size
        .checked_sub(4)
        .and_then(|n| data.get(18..18 + n))
        .ok_or_else(|| {
            corrupt(format!(
                "unsupported or truncated BMP header ({header_size})"
            ))
        })?;
    let mut at = 18 + header.len();

    let (width, height, bits, compression, colors, padding, top_down);
    let mut masks = [0u32; 4];
    match header_size {
        12 => {
            width = usize::from(u16_at(header, 0).ok_or_else(truncated)?);
            height = usize::from(u16_at(header, 2).ok_or_else(truncated)?);
            bits = u16_at(header, 6).ok_or_else(truncated)?;
            compression = RAW;
            colors = 0;
            padding = 3;
            top_down = false;
        }
        40 | 52 | 56 | 64 | 108 | 124 => {
            top_down = header[7] == 0xFF;
            width = u32_at(header, 0).ok_or_else(truncated)? as usize;
            let stored = u32_at(header, 4).ok_or_else(truncated)?;
            height = if top_down {
                (1u64 << 32) as usize - stored as usize
            } else {
                stored as usize
            };
            bits = u16_at(header, 10).ok_or_else(truncated)?;
            compression = u32_at(header, 12).ok_or_else(truncated)?;
            colors = u32_at(header, 28).ok_or_else(truncated)? as usize;
            padding = 4;
            if compression == BITFIELDS {
                if header.len() >= 48 {
                    let count = if header.len() >= 52 { 4 } else { 3 };
                    for (i, mask) in masks.iter_mut().take(count).enumerate() {
                        *mask = u32_at(header, 36 + i * 4).ok_or_else(truncated)?;
                    }
                } else {
                    // The three masks follow the header.
                    for mask in masks.iter_mut().take(3) {
                        *mask = u32_at(data, at).ok_or_else(truncated)?;
                        at += 4;
                    }
                }
            }
        }
        _ => {
            return Err(corrupt(format!(
                "unsupported BMP header type ({header_size})"
            )));
        }
    }
    // Image.open checks the size before anything is decoded.
    check_size(width, height)?;
    let colors = if colors == 0 {
        1usize.checked_shl(u32::from(bits)).unwrap_or(0)
    } else {
        colors
    };
    let mut offset = offset;
    if offset == 14 + header_size && bits <= 8 {
        offset += padding * colors;
    }

    let mut layout = match bits {
        1 | 4 | 8 => Layout::Indexed(bits as u8),
        16 => Layout::Packed16 { green_bits: 5 },
        24 => Layout::Bytes {
            bytes: 3,
            r: 2,
            g: 1,
            b: 0,
        },
        32 => Layout::Bytes {
            bytes: 4,
            r: 2,
            g: 1,
            b: 0,
        },
        _ => return Err(corrupt(format!("unsupported BMP pixel depth ({bits})"))),
    };
    let rle = match compression {
        RAW => None,
        RLE8 | RLE4 => Some(compression == RLE4),
        BITFIELDS => {
            let rgb = [masks[0], masks[1], masks[2]];
            layout = match bits {
                32 => {
                    let (_, [r, g, b]) = MASKS_32
                        .iter()
                        .find(|(m, _)| *m == masks)
                        .ok_or_else(|| corrupt("unsupported BMP bitfields layout"))?;
                    Layout::Bytes {
                        bytes: 4,
                        r: *r,
                        g: *g,
                        b: *b,
                    }
                }
                24 if rgb == [0xFF0000, 0xFF00, 0xFF] => layout,
                16 if rgb == [0xF800, 0x7E0, 0x1F] => Layout::Packed16 { green_bits: 6 },
                16 if rgb == [0x7C00, 0x3E0, 0x1F] => layout,
                _ => return Err(corrupt("unsupported BMP bitfields layout")),
            };
            None
        }
        _ => {
            return Err(corrupt(format!(
                "unsupported BMP compression ({compression})"
            )));
        }
    };

    let mut palette: &[u8] = &[];
    if let Layout::Indexed(_) = layout {
        if !(1..=65536).contains(&colors) {
            return Err(corrupt(format!("unsupported BMP palette size ({colors})")));
        }
        let start = at.min(data.len());
        palette = &data[start..(start + padding * colors).min(data.len())];
        at = start + palette.len();
        let grey = (0..colors).all(|i| {
            let value = if colors == 2 { [0u8, 255][i] } else { i as u8 };
            palette.get(i * padding..i * padding + 3) == Some(&[value; 3][..])
        });
        if grey {
            layout = if colors <= 2 {
                Layout::Bilevel
            } else {
                Layout::Grey
            };
        } else if palette.len() / padding > 256 {
            // Pillow's putpalette refuses more than 256 entries.
            return Err(corrupt("invalid palette size"));
        }
    }

    // A tile offset of 0 is where the file was left: after the palette.
    if offset == 0 {
        offset = at;
    }

    // Raw rows are checked against the file before the picture is
    // allocated, so a short file cannot take the memory it declares.
    let raw = match rle {
        Some(_) => None,
        None => {
            let stride = (width * usize::from(bits)).div_ceil(32) * 4;
            let row_bytes = (width * layout.bits()).div_ceil(8);
            // Pillow maps a picture whose raw mode is its mode, `P` or `L`,
            // with rows at least `width` apart, when the file holds every
            // row. That is an 8-bit palette, or a grey one at any depth.
            let mapped = matches!(layout, Layout::Indexed(8) | Layout::Grey);
            let map_stride = stride.max(width);
            let stride = if mapped
                && offset
                    .checked_add(height * map_stride)
                    .is_some_and(|end| end <= data.len())
            {
                map_stride
            } else {
                // The raw decoder skips `stride - row_bytes` after a row.
                if stride < row_bytes {
                    return Err(corrupt("decoder error -8"));
                }
                let needed = (height - 1) * stride + row_bytes;
                if offset
                    .checked_add(needed)
                    .is_none_or(|end| end > data.len())
                {
                    return Err(truncated());
                }
                stride
            };
            Some((stride, row_bytes))
        }
    };
    if rle.is_some() && !matches!(layout, Layout::Indexed(_) | Layout::Bilevel | Layout::Grey) {
        return Err(corrupt("RLE compression needs a palette"));
    }

    let _large = large_decode(width * height * 4);
    let mut rgb = with_capacity(width * height * 3)?;
    rgb.resize(width * height * 3, 0);
    let colour = Colour::new(layout, palette, padding);
    match (rle, raw) {
        (Some(rle4), _) => {
            let indices = rle_decode(data, offset, width, height, rle4)?;
            for (i, row) in indices.chunks_exact(width).enumerate() {
                let y = if top_down { i } else { height - 1 - i };
                let out = &mut rgb[y * width * 3..(y + 1) * width * 3];
                for (px, &v) in out.chunks_exact_mut(3).zip(row) {
                    px.copy_from_slice(&colour.index(v));
                }
            }
        }
        (None, Some((stride, row_bytes))) => {
            for i in 0..height {
                let src = &data[offset + i * stride..offset + i * stride + row_bytes];
                let y = if top_down { i } else { height - 1 - i };
                let out = &mut rgb[y * width * 3..(y + 1) * width * 3];
                colour.row(src, out);
            }
        }
        (None, None) => unreachable!("raw rows are laid out whenever there is no RLE"),
    }
    Ok(Image::new(width, height, 3, rgb)?)
}

/// Turns samples into RGB.
struct Colour {
    layout: Layout,
    lookup: [[u8; 3]; 256],
}

impl Colour {
    fn new(layout: Layout, palette: &[u8], padding: usize) -> Self {
        let mut lookup = [[0u8; 3]; 256];
        for (entry, p) in lookup.iter_mut().zip(palette.chunks_exact(padding)) {
            *entry = [p[2], p[1], p[0]];
        }
        Colour { layout, lookup }
    }

    /// The colour of a whole-byte index, as the RLE decoder writes them.
    fn index(&self, v: u8) -> [u8; 3] {
        match self.layout {
            Layout::Indexed(_) => self.lookup[usize::from(v)],
            // Mode 1 holds the byte; `convert("RGB")` makes any non-zero
            // value white.
            Layout::Bilevel => {
                let v = if v != 0 { 255 } else { 0 };
                [v; 3]
            }
            _ => [v; 3],
        }
    }

    fn row(&self, src: &[u8], out: &mut [u8]) {
        let width = out.len() / 3;
        match self.layout {
            Layout::Indexed(8) => {
                for (px, &v) in out.chunks_exact_mut(3).zip(src) {
                    px.copy_from_slice(&self.lookup[usize::from(v)]);
                }
            }
            Layout::Indexed(4) => {
                for (x, px) in out.chunks_exact_mut(3).enumerate() {
                    let v = src[x / 2] >> (4 * (1 - x % 2)) & 0x0F;
                    px.copy_from_slice(&self.lookup[usize::from(v)]);
                }
            }
            Layout::Indexed(_) => {
                for (x, px) in out.chunks_exact_mut(3).enumerate() {
                    let v = src[x / 8] >> (7 - x % 8) & 1;
                    px.copy_from_slice(&self.lookup[usize::from(v)]);
                }
            }
            Layout::Bilevel => {
                for (x, px) in out.chunks_exact_mut(3).enumerate() {
                    let v = if src[x / 8] >> (7 - x % 8) & 1 != 0 {
                        255
                    } else {
                        0
                    };
                    px.fill(v);
                }
            }
            Layout::Grey => {
                for (px, &v) in out.chunks_exact_mut(3).zip(src) {
                    px.fill(v);
                }
            }
            Layout::Bytes { bytes, r, g, b } => {
                let (r, g, b) = (usize::from(r), usize::from(g), usize::from(b));
                for (px, s) in out
                    .chunks_exact_mut(3)
                    .zip(src.chunks_exact(usize::from(bytes)))
                {
                    px.copy_from_slice(&[s[r], s[g], s[b]]);
                }
            }
            Layout::Packed16 { green_bits } => {
                let red_shift = 5 + u32::from(green_bits);
                let green_max = (1u32 << green_bits) - 1;
                for (px, s) in out.chunks_exact_mut(3).zip(src.chunks_exact(2)) {
                    let v = u32::from(u16::from_le_bytes([s[0], s[1]]));
                    px.copy_from_slice(&[
                        ((v >> red_shift & 31) * 255 / 31) as u8,
                        ((v >> 5 & green_max) * 255 / green_max) as u8,
                        ((v & 31) * 255 / 31) as u8,
                    ]);
                }
            }
        }
        debug_assert_eq!(out.len(), width * 3);
    }
}

/// Pillow's `BmpRleDecoder`: palette indices, first row first as stored.
fn rle_decode(
    data: &[u8],
    offset: usize,
    width: usize,
    height: usize,
    rle4: bool,
) -> Result<Vec<u8>, DecodeError> {
    let total = width * height;
    let mut out = with_capacity(total)?;
    let mut x = 0usize;
    let mut at = offset;
    while out.len() < total {
        let (Some(&count), Some(&byte)) = (data.get(at), data.get(at + 1)) else {
            break;
        };
        at += 2;
        if count != 0 {
            let n = if x + usize::from(count) > width {
                width.saturating_sub(x)
            } else {
                usize::from(count)
            };
            if rle4 {
                let pair = [byte >> 4, byte & 0x0F];
                out.extend((0..n).map(|i| pair[i % 2]));
            } else {
                out.extend(std::iter::repeat_n(byte, n));
            }
            x += n;
            continue;
        }
        match byte {
            // End of line: pad to the start of the next row.
            0 => {
                let pad = (width - out.len() % width) % width;
                out.extend(std::iter::repeat_n(0, pad));
                x = 0;
            }
            // End of bitmap.
            1 => break,
            // Delta: skip right and up, as zeros.
            2 => {
                let Some(step) = data.get(at..at + 2) else {
                    break;
                };
                at += 2;
                let skip =
                    (usize::from(step[0]) + usize::from(step[1]) * width).min(total - out.len());
                out.extend(std::iter::repeat_n(0, skip));
                x = out.len() % width;
            }
            // Absolute run of `byte` indices.
            run => {
                let count = usize::from(run).min(total - out.len());
                let byte_count = if rle4 { count.div_ceil(2) } else { count };
                let start = at.min(data.len());
                let read = &data[start..(start + byte_count).min(data.len())];
                at = start + read.len();
                if rle4 {
                    for (i, &v) in read.iter().enumerate() {
                        out.push(v >> 4);
                        if i * 2 + 1 < count {
                            out.push(v & 0x0F);
                        }
                    }
                } else {
                    out.extend_from_slice(read);
                }
                if read.len() < byte_count || out.len() == total {
                    break;
                }
                x += usize::from(run);
                // Runs are padded to a 16-bit boundary in the file.
                if !at.is_multiple_of(2) {
                    at += 1;
                }
            }
        }
    }
    if out.len() < total {
        return Err(corrupt("not enough image data"));
    }
    out.truncate(total);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_one_pixel_bmp_is_stored_blue_first() {
        let mut bmp = b"BM".to_vec();
        bmp.extend_from_slice(&58u32.to_le_bytes());
        bmp.extend_from_slice(&[0; 4]);
        bmp.extend_from_slice(&54u32.to_le_bytes());
        bmp.extend_from_slice(&40u32.to_le_bytes());
        bmp.extend_from_slice(&1i32.to_le_bytes());
        bmp.extend_from_slice(&1i32.to_le_bytes());
        bmp.extend_from_slice(&1u16.to_le_bytes());
        bmp.extend_from_slice(&24u16.to_le_bytes());
        bmp.extend_from_slice(&[0; 24]);
        bmp.extend_from_slice(&[30, 20, 10, 0]);
        assert_eq!(decode(&bmp).unwrap().row(0), [10, 20, 30]);
    }
}
