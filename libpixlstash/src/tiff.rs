//! A TIFF's first image, as Pillow's `Image.open(path).convert("RGB")` gives
//! it.
//!
//! Pillow reads a TIFF in one of two ways, and this follows both:
//!
//! - **Uncompressed**, with Pillow's own raw decoder (`ImageFile.load`): one
//!   tile per strip or tile offset, laid out by `TiffImageFile._setup`,
//!   sorted by offset, with consecutive duplicates dropped. Pixels no tile
//!   covers stay at zero.
//! - **Compressed**, with libtiff (`TiffDecode.c`): every strip or tile in
//!   turn, each decompressed whole, with the horizontal predictor undone.
//!   A JPEG-compressed YCbCr picture is turned into RGB by libjpeg.
//!
//! The pixel layout comes from Pillow's `OPEN_INFO` table, and the samples
//! become RGB as Pillow's unpackers and `convert("RGB")` make them: 16-bit
//! colour keeps the high byte, 16-bit grey clips at 255, premultiplied alpha
//! is divided out, CMYK is `255 - k` scaled, and the palette keeps the high
//! byte of each `ColorMap` entry.
//!
//! Pillow 13 turns a TIFF upright when it loads it, by its own orientation
//! tag or else the XMP's, so the picture comes back upright here too.
//!
//! What Pillow reads but this does not is refused as
//! [`DecodeError::Unsupported`]: BigTIFF, fax, old-style JPEG and the newer
//! codecs, planar storage, JPEG with fill order 2, JPEG other than grey, RGB
//! or YCbCr, subsampled RGB JPEG, uncompressed YCbCr, the floating-point
//! predictor, and the signed, 12-bit, 32-bit whole-number and CIELab layouts.
//!
//! Damaged files are refused where Pillow refuses them, with one exception:
//! libtiff also refuses some broken directories (an entry pointing past the
//! file, a strip count that disagrees with the size) that this reads, as long
//! as the strips it needs are there.
//!
//! Pillow takes the sizes in a file's tags on trust. Here the strips are
//! checked against the file before the picture is allocated, codecs grow
//! their buffers with what they really decode, and strips or tiles that
//! declare far more than the picture needs are refused: see
//! `within_budget`.

use crate::decode::{
    DecodeError, decode_jpeg, decode_jpeg_unconverted, jpeg_size, large_decode, with_capacity,
};
use crate::exif::{self, Entry};
use crate::image::check_size;
use crate::{Image, orient};

const WIDTH: u16 = 256;
const HEIGHT: u16 = 257;
const BITS_PER_SAMPLE: u16 = 258;
const COMPRESSION: u16 = 259;
const PHOTOMETRIC: u16 = 262;
const FILL_ORDER: u16 = 266;
const STRIP_OFFSETS: u16 = 273;
const SAMPLES_PER_PIXEL: u16 = 277;
const ROWS_PER_STRIP: u16 = 278;
const STRIP_BYTE_COUNTS: u16 = 279;
const PLANAR: u16 = 284;
const PREDICTOR: u16 = 317;
const COLOR_MAP: u16 = 320;
const TILE_WIDTH: u16 = 322;
const TILE_LENGTH: u16 = 323;
const TILE_OFFSETS: u16 = 324;
const TILE_BYTE_COUNTS: u16 = 325;
const EXTRA_SAMPLES: u16 = 338;
const SAMPLE_FORMAT: u16 = 339;
const JPEG_TABLES: u16 = 347;
const XMP: u16 = 700;
const WINDOWS_MEDIA_PHOTO: u16 = 0xBC01;

/// Pillow's `MAX_SAMPLESPERPIXEL`.
const MAX_SAMPLES: i64 = 6;

/// Whether `data` starts like a TIFF, as Pillow's `_accept` says.
pub fn sniff(data: &[u8]) -> bool {
    data.get(..4).is_some_and(|head| {
        matches!(
            head,
            b"MM\x00\x2a"
                | b"II\x2a\x00"
                | b"MM\x2a\x00"
                | b"II\x00\x2a"
                | b"MM\x00\x2b"
                | b"II\x2b\x00"
        )
    })
}

fn corrupt(message: impl Into<String>) -> DecodeError {
    DecodeError::Corrupt(message.into())
}

fn unsupported(message: impl Into<String>) -> DecodeError {
    DecodeError::Unsupported(message.into())
}

fn truncated() -> DecodeError {
    corrupt("image file is truncated")
}

/// IFD0's tags.
struct Tags<'a> {
    big: bool,
    entries: Vec<Entry<'a>>,
}

impl<'a> Tags<'a> {
    fn get(&self, tag: u16) -> Option<&Entry<'a>> {
        self.entries.iter().find(|e| e.tag == tag)
    }

    fn has(&self, tag: u16) -> bool {
        self.get(tag).is_some()
    }

    /// How many values a tag holds, without reading them.
    fn count(&self, tag: u16) -> usize {
        self.get(tag).map_or(0, |e| e.count())
    }

    /// A tag's whole-number values. Pillow reads bytes, text and fractions
    /// as other types, which then fail where a number is needed.
    ///
    /// The strip and tile offsets and byte counts are checked against the
    /// budget before they are read (`offsets_within_budget`). Any other tag
    /// holds a few values in a picture that opens, or a colour map of at
    /// most 196,608; one with more than [`MAX_VALUES`] is refused unread.
    fn list(&self, tag: u16) -> Result<Option<Vec<i64>>, DecodeError> {
        let Some(entry) = self.get(tag) else {
            return Ok(None);
        };
        let count = entry.count();
        let offsets = [
            STRIP_OFFSETS,
            STRIP_BYTE_COUNTS,
            TILE_OFFSETS,
            TILE_BYTE_COUNTS,
        ];
        if count > MAX_VALUES && !offsets.contains(&tag) {
            return Err(unsupported(format!("TIFF tag {tag} with {count} values")));
        }
        let mut values = Vec::new();
        values
            .try_reserve_exact(count)
            .map_err(|e| DecodeError::OutOfMemory(format!("tag {tag}, {count} values: {e}")))?;
        for index in 0..count {
            let value = entry
                .int(index, self.big)
                .ok_or_else(|| corrupt(format!("tag {tag} is not a whole number")))?;
            values.push(value);
        }
        Ok(Some(values))
    }

    /// A tag Pillow declares to hold one value. It keeps the first of
    /// several, so only the first is read.
    fn scalar(&self, tag: u16) -> Result<Option<i64>, DecodeError> {
        let Some(entry) = self.get(tag) else {
            return Ok(None);
        };
        entry
            .int(0, self.big)
            .map(Some)
            .ok_or_else(|| corrupt(format!("tag {tag} is not a whole number")))
    }
}

/// The most values [`Tags::list`] reads from a tag other than the strip
/// and tile offsets and byte counts.
const MAX_VALUES: usize = 1 << 20;

/// How a pixel's samples become RGB.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Layout {
    /// `1`, `1;I`: one bit, 255 where it is set, or where it is clear when
    /// white is zero.
    Bilevel { white_is_zero: bool },
    /// `L;2`, `L;4`, `L` and their inverted forms.
    Grey { bits: u8, invert: bool },
    /// `LX`, `LA`: grey and one more byte, dropped.
    GreyAndMore,
    /// `I;16`, `I;16B`: clipped at 255.
    Grey16,
    /// `P;1` to `P`, and `PX`, `PA` with `step` 2.
    Palette { bits: u8, step: u8 },
    /// `RGB` to `RGBAXX`, 8 or 16 bits a sample, the alpha in the fourth
    /// sample premultiplied or not.
    Rgb {
        samples: u8,
        wide: bool,
        premultiplied: bool,
    },
    /// `CMYK` to `CMYKXX`, 8 or 16 bits a sample.
    Cmyk { samples: u8, wide: bool },
    /// `F;32F`, `F;32BF`: 32-bit floats, truncated and clipped to 0 to 255.
    Float,
}

impl Layout {
    /// Bits a pixel takes in a row.
    fn bits(self) -> usize {
        match self {
            Layout::Bilevel { .. } => 1,
            Layout::Grey { bits, .. } => usize::from(bits),
            Layout::GreyAndMore | Layout::Grey16 => 16,
            Layout::Float => 32,
            Layout::Palette { bits, step } => usize::from(bits) * usize::from(step),
            Layout::Rgb { samples, wide, .. } | Layout::Cmyk { samples, wide } => {
                usize::from(samples) * if wide { 16 } else { 8 }
            }
        }
    }
}

/// What Pillow's `OPEN_INFO` gives for a picture.
enum Kind {
    Layout(Layout),
    /// A layout Pillow reads that this does not.
    Unsupported(&'static str),
    /// JPEG-compressed YCbCr, which libjpeg turns into RGB.
    YCbCr,
    /// A layout Pillow opens but cannot turn into RGB.
    Fails(&'static str),
}

/// Pillow's `OPEN_INFO`, for (byte order, photometric, sample format, fill
/// order, bits per sample, extra samples); `None` where Pillow has no entry.
fn open_info(
    big: bool,
    photo: i64,
    format: &[i64],
    fill: i64,
    bits: &[i64],
    extra: &[i64],
) -> Option<Kind> {
    use Kind::{Layout as L, Unsupported as U};
    let either_fill = fill == 1 || fill == 2;
    let all = |b: i64, n: usize| bits.len() == n && bits.iter().all(|&v| v == b);
    let rgb = |samples: u8, wide: bool, premultiplied: bool| {
        L(Layout::Rgb {
            samples,
            wide,
            premultiplied,
        })
    };
    Some(match (photo, format) {
        (0 | 1, [1]) if either_fill && bits.len() == 1 && extra.is_empty() => {
            let invert = photo == 0;
            match bits[0] {
                1 => L(Layout::Bilevel {
                    white_is_zero: invert,
                }),
                2 | 4 | 8 => L(Layout::Grey {
                    bits: bits[0] as u8,
                    invert,
                }),
                // Pillow does not invert 16-bit grey whose white is zero.
                16 if fill == 1 && (!big || photo == 1) => L(Layout::Grey16),
                // I;16R: each byte's bits reversed.
                16 if fill == 2 && !big && photo == 1 => L(Layout::Grey16),
                12 if fill == 1 && !big && photo == 1 => U("12-bit grey"),
                32 if fill == 1 && !big && photo == 1 => U("32-bit grey"),
                _ => return None,
            }
        }
        (1, [2]) if fill == 1 && extra.is_empty() && bits.len() == 1 => match bits[0] {
            // Pillow reads signed 8-bit grey as unsigned.
            8 => L(Layout::Grey {
                bits: 8,
                invert: false,
            }),
            16 | 32 => U("signed grey"),
            _ => return None,
        },
        (0 | 1, [3]) if fill == 1 && extra.is_empty() && bits == [32] => L(Layout::Float),
        (1, [1]) if fill == 1 && all(8, 2) => match extra {
            [0] | [2] => L(Layout::GreyAndMore),
            // Pillow opens it as La, which convert("RGB") refuses.
            [1] => Kind::Fails("conversion from La to L not supported"),
            _ => return None,
        },
        (2, [1]) if fill == 2 && all(8, 3) && extra.is_empty() => rgb(3, false, false),
        (2, [1]) if fill == 1 => match (bits.len(), extra) {
            (3, []) if all(8, 3) => rgb(3, false, false),
            (4, [] | [0] | [2] | [999]) if all(8, 4) => rgb(4, false, false),
            (4, [1]) if all(8, 4) => rgb(4, false, true),
            (5, [0, 0] | [2, 0]) if all(8, 5) => rgb(5, false, false),
            (5, [1, 0]) if all(8, 5) => rgb(5, false, true),
            (6, [0, 0, 0] | [2, 0, 0]) if all(8, 6) => rgb(6, false, false),
            (6, [1, 0, 0]) if all(8, 6) => rgb(6, false, true),
            (3, []) if all(16, 3) => rgb(3, true, false),
            (4, [] | [0] | [2]) if all(16, 4) => rgb(4, true, false),
            (4, [1]) if all(16, 4) => rgb(4, true, true),
            _ => return None,
        },
        (3, [1]) if bits.len() == 1 && extra.is_empty() && either_fill => match bits[0] {
            1 | 2 | 4 | 8 => L(Layout::Palette {
                bits: bits[0] as u8,
                step: 1,
            }),
            _ => return None,
        },
        (3, [1]) if fill == 1 && all(8, 2) && matches!(extra, [0] | [2]) => {
            L(Layout::Palette { bits: 8, step: 2 })
        }
        (5, [1]) if fill == 1 => match (bits.len(), extra) {
            (4, []) if all(8, 4) => L(Layout::Cmyk {
                samples: 4,
                wide: false,
            }),
            (5, [0]) if all(8, 5) => L(Layout::Cmyk {
                samples: 5,
                wide: false,
            }),
            (6, [0, 0]) if all(8, 6) => L(Layout::Cmyk {
                samples: 6,
                wide: false,
            }),
            (4, []) if all(16, 4) => L(Layout::Cmyk {
                samples: 4,
                wide: true,
            }),
            _ => return None,
        },
        (6, [1]) if fill == 1 && extra.is_empty() && all(8, 3) => Kind::YCbCr,
        // Pillow reads one-sample YCbCr as grey.
        (6, [1]) if fill == 1 && extra.is_empty() && all(8, 1) => L(Layout::Grey {
            bits: 8,
            invert: false,
        }),
        (8, [1]) if fill == 1 && extra.is_empty() && all(8, 3) => U("CIELab"),
        _ => return None,
    })
}

/// The colour table of a palette picture: Pillow keeps the high byte of
/// each entry, and reads the table as three planes of a third of it each.
fn palette(tags: &Tags<'_>) -> Result<[[u8; 3]; 256], DecodeError> {
    let map = tags
        .list(COLOR_MAP)?
        .ok_or_else(|| corrupt("a palette picture without a colour map"))?;
    let n = map.len() / 3;
    if n > 256 {
        return Err(corrupt("invalid palette size"));
    }
    let mut lookup = [[0u8; 3]; 256];
    for (i, entry) in lookup.iter_mut().take(n).enumerate() {
        // Python's `b // 256` on the value as stored.
        let high = |v: i64| v.div_euclid(256) as u8;
        *entry = [high(map[i]), high(map[i + n]), high(map[i + 2 * n])];
    }
    Ok(lookup)
}

/// Turns a row of samples into RGB.
struct Unpacker {
    layout: Layout,
    big: bool,
    /// Whether floats are read little-endian. libtiff hands Pillow its
    /// samples in the machine's order, and Pillow then reads a big-endian
    /// file's floats as big-endian all the same; so through libtiff they
    /// are read little-endian whatever the file says.
    float_little: bool,
    lookup: [[u8; 3]; 256],
}

impl Unpacker {
    /// The RGB of a pixel whose stored samples are all zero.
    fn zero(&self) -> [u8; 3] {
        match self.layout {
            Layout::Palette { .. } => self.lookup[0],
            Layout::Cmyk { .. } => [255; 3],
            _ => [0; 3],
        }
    }

    /// The high byte of a 16-bit sample.
    fn high(&self, s: &[u8]) -> u8 {
        if self.big { s[0] } else { s[1] }
    }

    fn row(&self, src: &[u8], out: &mut [u8]) {
        let pixels = out.chunks_exact_mut(3);
        match self.layout {
            Layout::Bilevel { white_is_zero } => {
                for (x, px) in pixels.enumerate() {
                    let set = src[x / 8] >> (7 - x % 8) & 1 != 0;
                    px.fill(if set != white_is_zero { 255 } else { 0 });
                }
            }
            Layout::Grey { bits: 8, invert } => {
                for (px, &v) in pixels.zip(src) {
                    px.fill(if invert { !v } else { v });
                }
            }
            Layout::Grey { bits, invert } => {
                let per_byte = 8 / usize::from(bits);
                let mask = (1u8 << bits) - 1;
                let scale = 255 / mask;
                for (x, px) in pixels.enumerate() {
                    let shift = 8 - usize::from(bits) * (x % per_byte + 1);
                    let v = (src[x / per_byte] >> shift & mask) * scale;
                    px.fill(if invert { 255 - v } else { v });
                }
            }
            Layout::GreyAndMore => {
                for (px, s) in pixels.zip(src.chunks_exact(2)) {
                    px.fill(s[0]);
                }
            }
            Layout::Grey16 => {
                for (px, s) in pixels.zip(src.chunks_exact(2)) {
                    let (high, low) = if self.big { (s[0], s[1]) } else { (s[1], s[0]) };
                    px.fill(if high == 0 { low } else { 255 });
                }
            }
            Layout::Palette { bits: 8, step } => {
                for (px, s) in pixels.zip(src.chunks_exact(usize::from(step))) {
                    px.copy_from_slice(&self.lookup[usize::from(s[0])]);
                }
            }
            Layout::Palette { bits, .. } => {
                let per_byte = 8 / usize::from(bits);
                let mask = (1u8 << bits) - 1;
                for (x, px) in pixels.enumerate() {
                    let shift = 8 - usize::from(bits) * (x % per_byte + 1);
                    let i = src[x / per_byte] >> shift & mask;
                    px.copy_from_slice(&self.lookup[usize::from(i)]);
                }
            }
            Layout::Rgb {
                samples,
                wide,
                premultiplied,
            } => {
                let width = if wide { 2 } else { 1 };
                let sample = |s: &[u8], i: usize| {
                    if wide { self.high(&s[i * 2..]) } else { s[i] }
                };
                for (px, s) in pixels.zip(src.chunks_exact(usize::from(samples) * width)) {
                    let rgb = [sample(s, 0), sample(s, 1), sample(s, 2)];
                    if !premultiplied {
                        px.copy_from_slice(&rgb);
                        continue;
                    }
                    // Pillow's unpackRGBa.
                    let a = u32::from(sample(s, 3));
                    match a {
                        0 => px.fill(0),
                        255 => px.copy_from_slice(&rgb),
                        _ => {
                            for (o, &c) in px.iter_mut().zip(&rgb) {
                                *o = (u32::from(c) * 255 / a).min(255) as u8;
                            }
                        }
                    }
                }
            }
            Layout::Float => {
                for (px, s) in pixels.zip(src.chunks_exact(4)) {
                    let b = [s[0], s[1], s[2], s[3]];
                    let v = if self.float_little {
                        f32::from_le_bytes(b)
                    } else {
                        f32::from_be_bytes(b)
                    };
                    // Pillow's f2l; `as` saturates, and NaN is 0.
                    px.fill(v as u8);
                }
            }
            Layout::Cmyk { samples, wide } => {
                let width = if wide { 2 } else { 1 };
                for (px, s) in pixels.zip(src.chunks_exact(usize::from(samples) * width)) {
                    let sample = |i: usize| {
                        if wide {
                            i32::from(self.high(&s[i * 2..]))
                        } else {
                            i32::from(s[i])
                        }
                    };
                    // Pillow's cmyk2rgb.
                    let nk = 255 - sample(3);
                    for (i, o) in px.iter_mut().enumerate() {
                        let t = sample(i) * nk + 128;
                        let scaled = ((t >> 8) + t) >> 8;
                        *o = (nk - scaled).clamp(0, 255) as u8;
                    }
                }
            }
        }
    }
}

/// What libjpeg does with a JPEG-compressed TIFF's colour.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum JpegColour {
    /// YCbCr to RGB.
    Convert,
    /// Three samples as stored.
    AsStored,
    /// One grey sample.
    Grey,
}

/// The compressions libtiff decodes here.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Codec {
    Lzw,
    Deflate,
    PackBits,
    Jpeg,
}

/// Decode a TIFF's first image to RGB, upright, as Pillow does.
///
/// # Errors
///
/// [`DecodeError::Format`] for anything but a TIFF, [`DecodeError::Image`]
/// over the pixel limit, [`DecodeError::Unsupported`] for a layout or
/// compression this does not read, [`DecodeError::Corrupt`] for a damaged
/// file, and [`DecodeError::OutOfMemory`].
pub fn decode(data: &[u8]) -> Result<Image, DecodeError> {
    if !sniff(data) {
        return Err(DecodeError::Format);
    }
    if data.starts_with(b"II\x2b\x00") {
        return Err(unsupported("BigTIFF"));
    }
    let (big, entries) = exif::tiff_ifd0(data).map_err(|()| corrupt("not a TIFF file"))?;
    let tags = Tags { big, entries };
    if tags.has(WINDOWS_MEDIA_PHOTO) {
        return Err(corrupt("Windows Media Photo files not yet supported"));
    }

    let compression = tags.scalar(COMPRESSION)?.unwrap_or(1);
    let codec = match compression {
        1 => None,
        5 => Some(Codec::Lzw),
        7 => Some(Codec::Jpeg),
        8 | 32946 => Some(Codec::Deflate),
        32773 => Some(Codec::PackBits),
        other => return Err(unsupported(format!("TIFF compression {other}"))),
    };
    let planar = tags.scalar(PLANAR)?.unwrap_or(1);
    let photo = tags.scalar(PHOTOMETRIC)?.unwrap_or(0);
    let fill = tags.scalar(FILL_ORDER)?.unwrap_or(1);
    let (Some(width), Some(height)) = (tags.scalar(WIDTH)?, tags.scalar(HEIGHT)?) else {
        return Err(corrupt("missing dimensions"));
    };
    let width = usize::try_from(width).map_err(|_| corrupt("invalid dimensions"))?;
    let height = usize::try_from(height).map_err(|_| corrupt("invalid dimensions"))?;

    let mut format = tags.list(SAMPLE_FORMAT)?.unwrap_or_else(|| vec![1]);
    if format.len() > 1 && format.iter().all(|&f| f == format[0]) {
        format.truncate(1);
    }
    let mut bits = tags.list(BITS_PER_SAMPLE)?.unwrap_or_else(|| vec![1]);
    let mut extra = tags.list(EXTRA_SAMPLES)?.unwrap_or_default();
    let mut samples = tags.scalar(SAMPLES_PER_PIXEL)?.unwrap_or(1);
    if planar == 2 && !extra.is_empty() && extra.iter().max() == Some(&0) {
        bits.truncate(bits.len().saturating_sub(extra.len()));
        samples -= extra.len() as i64;
        extra.clear();
    }
    if samples > MAX_SAMPLES {
        return Err(corrupt("invalid value for samples per pixel"));
    }
    match usize::try_from(samples) {
        Ok(n) if n < bits.len() => bits.truncate(n),
        Ok(n) if n > bits.len() && bits.len() == 1 => bits = vec![bits[0]; n],
        _ => {}
    }
    if i64::try_from(bits.len()) != Ok(samples) {
        return Err(corrupt("unknown data organization"));
    }
    let kind = open_info(big, photo, &format, fill, &bits, &extra)
        .ok_or_else(|| corrupt("unknown pixel mode"))?;
    // The bytes a pixel takes where Pillow's mode and raw mode are the same
    // memory-mappable mode: L, P, I;16, I;16B, RGBA or CMYK.
    let mapped_pixel = match (photo, &format[..], &bits[..], &extra[..]) {
        _ if fill != 1 => None,
        (1, [1 | 2], [8], []) | (3 | 6, [1], [8], []) => Some(1),
        (0, [1], [16], []) if !big => Some(2),
        (1, [1], [16], []) => Some(2),
        (2, [1], [8, 8, 8, 8], [] | [2] | [999]) | (5, [1], [8, 8, 8, 8], []) => Some(4),
        _ => None,
    };
    // Image.open checks the size before anything is decoded.
    check_size(width, height)?;

    let layout = match kind {
        Kind::Unsupported(what) => return Err(unsupported(format!("{what} TIFF"))),
        Kind::Fails(message) => return Err(corrupt(message)),
        Kind::Layout(layout) => layout,
        Kind::YCbCr if codec == Some(Codec::Jpeg) && planar == 1 => Layout::Rgb {
            samples: 3,
            wide: false,
            premultiplied: false,
        },
        Kind::YCbCr => return Err(unsupported("YCbCr TIFF without JPEG compression")),
    };
    // libtiff has libjpeg turn YCbCr into RGB, and leaves RGB and grey as
    // stored.
    let jpeg = match codec {
        Some(Codec::Jpeg) => Some(match (photo, layout) {
            (6, Layout::Rgb { .. }) => JpegColour::Convert,
            (
                1,
                Layout::Grey {
                    bits: 8,
                    invert: false,
                },
            ) => JpegColour::Grey,
            (
                2,
                Layout::Rgb {
                    samples: 3,
                    wide: false,
                    premultiplied: false,
                },
            ) => JpegColour::AsStored,
            _ => {
                return Err(unsupported(
                    "JPEG-compressed TIFF other than grey, RGB or YCbCr",
                ));
            }
        }),
        _ => None,
    };
    if planar == 2 && (samples > 1 || codec.is_none()) {
        return Err(unsupported("planar TIFF"));
    }
    if codec.is_none() && fill == 2 && matches!((photo, &bits[..]), (3, [1 | 2 | 4]) | (0, [8])) {
        // Pillow has no unpacker for these; libtiff reverses the bits
        // itself, so compressed ones open.
        return Err(corrupt("unknown raw mode for given image mode"));
    }
    if codec.is_some() && photo == 3 && bits[0] < 8 {
        // libtiff refuses a palette picture of fewer than 8 bits without a
        // colour map of exactly three times 2 to the bits entries.
        let entries = tags
            .get(COLOR_MAP)
            .filter(|e| e.int(0, big).is_some())
            .map(|e| e.count());
        if entries != Some(3 << bits[0]) {
            return Err(corrupt("TIFF directory is missing required Colormap field"));
        }
    }
    if photo == 6 && matches!(codec, Some(c) if c != Codec::Jpeg) {
        // libtiff reads YCbCr through its RGBA interface, which needs three
        // samples; Pillow reads one-sample YCbCr as grey only uncompressed.
        return Err(if samples == 1 {
            corrupt("decoder error -2")
        } else {
            unsupported("YCbCr TIFF without JPEG compression")
        });
    }
    if fill == 2 && jpeg.is_some() {
        return Err(unsupported("JPEG-compressed TIFF with reversed bits"));
    }

    let lookup = if matches!(layout, Layout::Palette { .. }) {
        palette(&tags)?
    } else {
        [[0; 3]; 256]
    };
    let unpacker = Unpacker {
        layout,
        big,
        float_little: !big || codec.is_some(),
        lookup,
    };

    let _large = large_decode(width * height * 6);
    let mut rgb = Vec::new();
    let mut canvas = Canvas {
        rgb: &mut rgb,
        width,
        height,
        unpacker: &unpacker,
        // Pillow's raw decoder reads fill order 2 with a bit-reversing
        // unpacker; libtiff reverses the compressed bytes instead.
        reverse_bits: fill == 2 && codec.is_none(),
    };
    let (width, height) = match codec {
        None => read_raw(data, &tags, mapped_pixel, &mut canvas)?,
        Some(codec) => {
            read_compressed(data, &tags, codec, jpeg, fill == 2, &mut canvas)?;
            (width, height)
        }
    };

    let image = Image::new(width, height, 3, rgb)?;
    let xmp = tags
        .get(XMP)
        .filter(|e| matches!(e.kind, 1 | 7))
        .map(|e| e.value);
    let orientation = exif::tiff_orientation(data, xmp);
    if orientation == 1 {
        return Ok(image);
    }
    let buffer = with_capacity(image.data().len())?;
    Ok(orient::exif_transpose_into(&image, orientation, buffer)
        .expect("the orientation is always 1 to 8"))
}

/// The output, and how rows of samples are written into it. It is
/// allocated by [`Canvas::allocate`] once the strips are known to be there,
/// so a short file cannot take the memory of the size it declares.
struct Canvas<'a> {
    rgb: &'a mut Vec<u8>,
    width: usize,
    height: usize,
    unpacker: &'a Unpacker,
    reverse_bits: bool,
}

impl Canvas<'_> {
    /// Allocate the picture, every pixel at what a zero sample gives.
    fn allocate(&mut self) -> Result<(), DecodeError> {
        let pixels = self.width * self.height;
        *self.rgb = with_capacity(pixels * 3)?;
        let zero = self.unpacker.zero();
        for _ in 0..pixels {
            self.rgb.extend_from_slice(&zero);
        }
        Ok(())
    }

    /// Unpack `pixels` pixels of `src` into row `y` from column `x`.
    fn put(&mut self, x: usize, y: usize, pixels: usize, src: &[u8]) {
        let start = (y * self.width + x) * 3;
        let out = &mut self.rgb[start..start + pixels * 3];
        if self.reverse_bits {
            let flipped: Vec<u8> = src.iter().map(|b| b.reverse_bits()).collect();
            self.unpacker.row(&flipped, out);
        } else {
            self.unpacker.row(src, out);
        }
    }
}

/// Pillow's raw decoder over the tiles `_setup` lays out. Gives the size of
/// the picture it read, which is not the TIFF's own size in one case: see
/// [`mapped`].
fn read_raw(
    data: &[u8],
    tags: &Tags<'_>,
    mapped_pixel: Option<usize>,
    canvas: &mut Canvas<'_>,
) -> Result<(usize, usize), DecodeError> {
    let (xsize, ysize) = (canvas.width, canvas.height);
    let bits = canvas.unpacker.layout.bits();
    let picture = ysize * (xsize * bits).div_ceil(8);
    offsets_within_budget(tags, xsize * ysize * 3)?;
    let (mut offsets, w, h) = if tags.has(STRIP_OFFSETS) {
        let offsets = tags.list(STRIP_OFFSETS)?.unwrap_or_default();
        let rows = tags.scalar(ROWS_PER_STRIP)?.unwrap_or(ysize as i64);
        (offsets, xsize as i64, rows)
    } else if tags.has(TILE_OFFSETS) {
        let offsets = tags.list(TILE_OFFSETS)?.unwrap_or_default();
        let (Some(w), Some(h)) = (tags.scalar(TILE_WIDTH)?, tags.scalar(TILE_LENGTH)?) else {
            return Err(corrupt("invalid tile dimensions"));
        };
        (offsets, w, h)
    } else {
        return Err(corrupt("unknown data organization"));
    };
    if w == xsize as i64 && h == ysize as i64 {
        // Every tile covers the image: Pillow uses only the last offset.
        offsets = offsets.split_off(offsets.len().saturating_sub(1));
    }
    if w <= 0 || h <= 0 {
        return Err(corrupt("tile cannot extend outside image"));
    }
    let (w, h) = (w as usize, h as usize);
    // (x0, y0, x1, y1, offset, stride), as Pillow's tile list.
    let mut tiles = Vec::new();
    tiles
        .try_reserve_exact(offsets.len())
        .map_err(|e| DecodeError::OutOfMemory(format!("{} tiles: {e}", offsets.len())))?;
    let (mut x, mut y) = (0usize, 0usize);
    for &offset in &offsets {
        // The stride of a tile wider than the space left goes to Pillow's
        // decoder as an int; the tile's sides are cut to the picture.
        let stride = if x + w > xsize {
            w.checked_mul(bits)
                .map(|b| b / 8)
                .filter(|&s| s <= i32::MAX as usize)
                .ok_or_else(|| corrupt("signed integer is greater than maximum"))?
        } else {
            0
        };
        tiles.push((x, y, (x + w).min(xsize), (y + h).min(ysize), offset, stride));
        x += w;
        if x >= xsize {
            x = 0;
            y += h;
            if y >= ysize {
                y = 0;
            }
        }
    }
    if let ([(.., offset, stride)], Some(pixel_bytes)) = (&tiles[..], mapped_pixel)
        && let Some(size) = mapped(data, tags, canvas, *offset, *stride, pixel_bytes)?
    {
        return Ok(size);
    }
    // ImageFile.load: in file order, keeping the last of consecutive tiles
    // that differ only by their offset.
    tiles.sort_by_key(|t| t.4);
    tiles.dedup_by(|later, earlier| {
        let same = (later.0, later.1, later.2, later.3, later.5)
            == (earlier.0, earlier.1, earlier.2, earlier.3, earlier.5);
        if same {
            *earlier = *later;
        }
        same
    });
    // Every tile is checked, in Pillow's order, before the picture is
    // allocated: a tile Pillow cannot read fails the whole picture. The
    // check is made again as each tile is copied, rather than held in a
    // list as long as the tiles'.
    let read = |&(x0, y0, x1, y1, offset, stride): &(usize, usize, usize, usize, i64, usize)| {
        let offset = usize::try_from(offset).map_err(|_| corrupt("negative offset"))?;
        let pixels = x1 - x0;
        let row_bytes = (pixels * bits).div_ceil(8);
        let stride = if stride == 0 { row_bytes } else { stride };
        if stride < row_bytes {
            return Err(corrupt("decoder error -8"));
        }
        let rows = y1 - y0;
        let src = (rows - 1)
            .checked_mul(stride)
            .and_then(|n| n.checked_add(row_bytes))
            .and_then(|needed| data.get(offset..offset.checked_add(needed)?))
            .ok_or_else(truncated)?;
        Ok((x0, y0, pixels, row_bytes, stride, rows, src))
    };
    let mut total = 0usize;
    for tile in &tiles {
        let (.., row_bytes, _, rows, _) = read(tile)?;
        total = total.saturating_add(rows * row_bytes);
    }
    within_budget(total, picture)?;
    canvas.allocate()?;
    for tile in &tiles {
        let (x0, y0, pixels, row_bytes, stride, rows, src) = read(tile)?;
        for row in 0..rows {
            canvas.put(
                x0,
                y0 + row,
                pixels,
                &src[row * stride..row * stride + row_bytes],
            );
        }
    }
    Ok((xsize, ysize))
}

/// Pillow memory-maps an uncompressed picture of one tile whose raw mode is
/// its mode (8-bit grey or palette, RGBA, CMYK, 16-bit grey) when the file
/// holds all of it, and maps it at `Image.size`. For orientations 5 to 8
/// that size has its sides swapped already, so the rows are read at the
/// wrong length, and the picture is turned afterwards all the same. This
/// reads it the same way, into the canvas at that size.
fn mapped(
    data: &[u8],
    tags: &Tags<'_>,
    canvas: &mut Canvas<'_>,
    offset: i64,
    tile_stride: usize,
    pixel_bytes: usize,
) -> Result<Option<(usize, usize)>, DecodeError> {
    let offset = usize::try_from(offset).map_err(|_| corrupt("tile offset cannot be negative"))?;
    let swapped = matches!(
        tags.get(exif::ORIENTATION_TAG)
            .filter(|e| e.count() == 1)
            .and_then(|e| e.int(0, tags.big)),
        Some(5..=8)
    );
    let (width, height) = if swapped {
        (canvas.height, canvas.width)
    } else {
        (canvas.width, canvas.height)
    };
    let row_bytes = width * pixel_bytes;
    let stride = tile_stride.max(row_bytes);
    if height
        .checked_mul(stride)
        .and_then(|n| offset.checked_add(n))
        .is_none_or(|end| end > data.len())
    {
        // Pillow falls back to its raw decoder.
        return Ok(None);
    }
    canvas.width = width;
    canvas.height = height;
    canvas.allocate()?;
    for y in 0..height {
        let at = offset + y * stride;
        canvas.put(0, y, width, &data[at..at + row_bytes]);
    }
    Ok(Some((width, height)))
}

/// libtiff's reading of every strip or tile, as Pillow's `_decodeStrip` and
/// `_decodeTile` drive it.
fn read_compressed(
    data: &[u8],
    tags: &Tags<'_>,
    codec: Codec,
    jpeg_colour: Option<JpegColour>,
    reverse_bits: bool,
    canvas: &mut Canvas<'_>,
) -> Result<(), DecodeError> {
    let (xsize, ysize) = (canvas.width, canvas.height);
    let layout = canvas.unpacker.layout;
    let predictor = tags.scalar(PREDICTOR)?.unwrap_or(1);
    let sample_bytes = match layout {
        Layout::Rgb { wide: true, .. } | Layout::Cmyk { wide: true, .. } | Layout::Grey16 => 2,
        Layout::Float => 4,
        _ => 1,
    };
    let samples_per_pixel = layout.bits() / 8 / sample_bytes;
    // Only libtiff's LZW and Deflate codecs take a predictor; the others
    // ignore the tag.
    let predictor = match codec {
        Codec::Lzw | Codec::Deflate => predictor,
        Codec::PackBits | Codec::Jpeg => 1,
    };
    match predictor {
        1 => {}
        2 if layout.bits() >= 8 => {}
        2 => {
            return Err(corrupt(
                "horizontal differencing predictor not supported with fewer than 8 bits a sample",
            ));
        }
        3 if layout == Layout::Float => return Err(unsupported("TIFF floating-point predictor")),
        3 => {
            return Err(corrupt(
                "floating-point predictor not supported with whole-number samples",
            ));
        }
        _ => return Err(corrupt(format!("bad predictor value {predictor}"))),
    }
    let tables = match codec {
        Codec::Jpeg => tags.get(JPEG_TABLES).map(|e| e.value),
        _ => None,
    };
    let bits = layout.bits();
    let picture = ysize * (xsize * bits).div_ceil(8);
    offsets_within_budget(tags, xsize * ysize * 3)?;
    let tiled = tags.has(TILE_WIDTH);
    let (chunk_width, chunk_rows, offsets, counts) = if tiled {
        let (Some(tw), Some(th)) = (tags.scalar(TILE_WIDTH)?, tags.scalar(TILE_LENGTH)?) else {
            return Err(corrupt("invalid tile dimensions"));
        };
        let (Ok(tw), Ok(th)) = (usize::try_from(tw), usize::try_from(th)) else {
            return Err(corrupt("invalid tile dimensions"));
        };
        if tw == 0 || th == 0 {
            return Err(corrupt("invalid tile dimensions"));
        }
        (
            tw,
            th,
            tags.list(TILE_OFFSETS)?,
            tags.list(TILE_BYTE_COUNTS)?,
        )
    } else {
        let rows = match tags.scalar(ROWS_PER_STRIP)? {
            None | Some(0xFFFF_FFFF) => ysize,
            // Pillow's strip reader refuses any other count past INT_MAX.
            Some(r) if r > i64::from(i32::MAX) => return Err(corrupt("rows per strip too large")),
            Some(r) => usize::try_from(r).map_err(|_| corrupt("invalid rows per strip"))?,
        };
        if rows == 0 {
            return Err(corrupt("invalid rows per strip"));
        }
        (
            xsize,
            rows,
            tags.list(STRIP_OFFSETS)?,
            tags.list(STRIP_BYTE_COUNTS)?,
        )
    };
    let Some(offsets) = offsets else {
        return Err(corrupt("missing strip or tile offsets"));
    };
    // libtiff estimates the byte count of a single strip or tile when it is
    // missing or 0: the rest of the file.
    let counts = match counts {
        Some(counts) if offsets.len() != 1 || counts.first().is_some_and(|&c| c != 0) => counts,
        _ if offsets.len() == 1 => {
            let offset = usize::try_from(offsets[0]).unwrap_or(usize::MAX);
            vec![data.len().saturating_sub(offset) as i64]
        }
        _ => return Err(corrupt("missing strip or tile byte counts")),
    };
    // Pillow's tile reader: a side past INT_MAX, or a tile past INT_MAX - 1
    // bytes, is refused. Strips are no larger than the picture.
    let row_bytes = chunk_width
        .checked_mul(bits)
        .map(|b| b.div_ceil(8))
        .filter(|_| !tiled || chunk_width <= i32::MAX as usize && chunk_rows <= i32::MAX as usize)
        .filter(|&r| {
            !tiled
                || r.checked_mul(chunk_rows)
                    .is_some_and(|n| n < i32::MAX as usize)
        })
        .ok_or_else(|| corrupt("tile too large"))?;
    let across = xsize.div_ceil(chunk_width);
    if tiled {
        let tiles = across.saturating_mul(ysize.div_ceil(chunk_rows));
        within_budget(tiles.saturating_mul(chunk_rows * row_bytes), picture)?;
    }
    // A strip or tile that is not in the file fails the picture, wherever
    // it is: every one is checked before anything is decoded.
    let chunk = |index: usize| -> Result<&[u8], DecodeError> {
        let (Some(&offset), Some(&count)) = (offsets.get(index), counts.get(index)) else {
            return Err(corrupt(format!("strip or tile {index} is missing")));
        };
        let (Ok(offset), Ok(count)) = (usize::try_from(offset), usize::try_from(count)) else {
            return Err(corrupt(format!(
                "strip or tile {index} has a negative offset or size"
            )));
        };
        if count == 0 {
            return Err(corrupt(format!("strip or tile {index} is empty")));
        }
        offset
            .checked_add(count)
            .and_then(|end| data.get(offset..end))
            .ok_or_else(|| corrupt(format!("read error on strip or tile {index}")))
    };
    let down = ysize.div_ceil(chunk_rows);
    for index in 0..across * down {
        chunk(index)?;
    }
    // The picture is allocated once the first strip has decoded, so a file
    // whose strips hold almost nothing fails before taking its memory.
    let mut allocated = false;
    let mut buffer = Vec::new();
    for y in (0..ysize).step_by(chunk_rows) {
        // libtiff decodes the last strip only as far as the picture goes;
        // a tile is always whole.
        let rows = if tiled {
            chunk_rows
        } else {
            chunk_rows.min(ysize - y)
        };
        for (column, x) in (0..xsize).step_by(chunk_width).enumerate() {
            let index = y / chunk_rows * across + column;
            let compressed = chunk(index)?;
            let reversed: Vec<u8>;
            let compressed = if reverse_bits {
                reversed = compressed.iter().map(|b| b.reverse_bits()).collect();
                &reversed[..]
            } else {
                compressed
            };
            // Each codec grows the buffer with what it decodes.
            let size = rows * row_bytes;
            buffer.clear();
            match codec {
                Codec::Lzw => lzw(compressed, size, &mut buffer)?,
                Codec::Deflate => deflate(compressed, size, &mut buffer)?,
                Codec::PackBits => packbits(compressed, size, &mut buffer)?,
                Codec::Jpeg => {
                    // libtiff takes a last strip whose stream holds more rows
                    // than the picture has left.
                    let last_strip = !tiled && y + chunk_rows >= ysize;
                    let colour = jpeg_colour.expect("a JPEG TIFF's colour is decided up front");
                    jpeg(
                        tables,
                        compressed,
                        (chunk_width, rows),
                        last_strip,
                        picture,
                        colour,
                        &mut buffer,
                    )?
                }
            }
            if predictor == 2 {
                for row in buffer.chunks_exact_mut(row_bytes) {
                    undo_predictor(row, samples_per_pixel, sample_bytes, tags.big);
                }
            }
            if !allocated {
                canvas.allocate()?;
                allocated = true;
            }
            let pixels = chunk_width.min(xsize - x);
            for row in 0..rows.min(ysize - y) {
                canvas.put(
                    x,
                    y + row,
                    pixels,
                    &buffer[row * row_bytes..(row + 1) * row_bytes],
                );
            }
        }
    }
    Ok(())
}

/// Refuse strips or tiles that declare far more data than the picture
/// needs. Tiles pad a small picture to whole tiles, so some excess is
/// normal; past this, Pillow would spend minutes decoding data that is
/// almost all thrown away.
fn within_budget(declared: usize, picture: usize) -> Result<(), DecodeError> {
    let budget = picture.saturating_mul(4).max(256 << 20);
    if declared > budget {
        return Err(unsupported(format!(
            "TIFF whose strips or tiles hold {declared} bytes for a picture of {picture}"
        )));
    }
    Ok(())
}

/// What each strip or tile offset or byte count costs to hold, in this
/// decoder's lists: a strip or tile has one of each, 128 bytes in all.
const OFFSET_COST: usize = 64;

/// Refuse more strip or tile offsets than a picture of this size can
/// have, from the tags' lengths, before any list of them is built: a value
/// can take one byte in the file and far more once read. The lists may take
/// as much as the picture's RGB canvas, or 64 MiB for a small picture. A
/// tile of 16 by 16 pixels, the smallest TIFF allows, has six times its own
/// cost in canvas; a one-row strip, once the picture is 43 pixels wide.
fn offsets_within_budget(tags: &Tags<'_>, canvas: usize) -> Result<(), DecodeError> {
    let values = [
        STRIP_OFFSETS,
        STRIP_BYTE_COUNTS,
        TILE_OFFSETS,
        TILE_BYTE_COUNTS,
    ]
    .iter()
    .map(|&tag| tags.count(tag))
    .fold(0usize, usize::saturating_add);
    if values.saturating_mul(OFFSET_COST) > canvas.max(64 << 20) {
        return Err(unsupported(format!(
            "TIFF with {values} strip or tile offsets for a canvas of {canvas} bytes"
        )));
    }
    Ok(())
}

/// libtiff's horizontal predictor: each sample adds the one a pixel before,
/// as a whole number of the sample's width.
fn undo_predictor(row: &mut [u8], samples: usize, sample_bytes: usize, big: bool) {
    let step = samples * sample_bytes;
    let mut i = step;
    while i + sample_bytes <= row.len() {
        let (before, here) = row.split_at_mut(i);
        let previous = &before[i - step..i - step + sample_bytes];
        let here = &mut here[..sample_bytes];
        match sample_bytes {
            1 => here[0] = here[0].wrapping_add(previous[0]),
            2 => {
                let read = |b: &[u8]| {
                    if big {
                        u16::from_be_bytes([b[0], b[1]])
                    } else {
                        u16::from_le_bytes([b[0], b[1]])
                    }
                };
                let v = read(here).wrapping_add(read(previous));
                here.copy_from_slice(&if big {
                    v.to_be_bytes()
                } else {
                    v.to_le_bytes()
                });
            }
            _ => {
                let read = |b: &[u8]| {
                    let b = [b[0], b[1], b[2], b[3]];
                    if big {
                        u32::from_be_bytes(b)
                    } else {
                        u32::from_le_bytes(b)
                    }
                };
                let v = read(here).wrapping_add(read(previous));
                here.copy_from_slice(&if big {
                    v.to_be_bytes()
                } else {
                    v.to_le_bytes()
                });
            }
        }
        i += sample_bytes;
    }
}

/// libtiff's LZW (`tif_lzw.c`, `LZWDecode` and `LZWDecodeCompat`): MSB
/// first with the early code-size change, or the old LSB-first form when the
/// strip starts as libtiff recognises it. Decoding stops once the strip is
/// full; a strip that ends first is an error.
fn lzw(src: &[u8], size: usize, out: &mut Vec<u8>) -> Result<(), DecodeError> {
    let old_style = src.len() >= 2 && src[0] == 0 && src[1] & 1 != 0;
    let result = if old_style {
        lzw_old(src, size, out)
    } else {
        lzw_new(src, size, out)
    };
    result.map_err(|message| match message {
        NO_MEMORY => DecodeError::OutOfMemory(format!("LZW: {size} bytes")),
        message => corrupt(format!("LZW: {message}")),
    })
}

const NO_MEMORY: &str = "out of memory";

/// Room for `n` more bytes in a strip of `size`. The buffer grows with what
/// the strip's data really holds, not with the size its tags declare.
fn room(out: &mut Vec<u8>, n: usize, size: usize) -> Result<(), &'static str> {
    if out.capacity() - out.len() < n {
        let extra = n.max(out.len()).max(1 << 16).min(size - out.len());
        out.try_reserve_exact(extra).map_err(|_| NO_MEMORY)?;
    }
    Ok(())
}

/// Write `code`'s string, or as much of it as the strip has room for.
fn put_string(
    table: &LzwTable,
    code: usize,
    size: usize,
    out: &mut Vec<u8>,
) -> Result<(), &'static str> {
    let n = usize::from(table.length[code]).min(size - out.len());
    room(out, n, size)?;
    let start = out.len();
    out.resize(start + n, 0);
    table.emit(code, &mut out[start..]);
    Ok(())
}

/// libtiff's table size: 4096 codes plus 1024 for old files.
const LZW_TABLE: usize = 4095 + 1024;
const LZW_CLEAR: usize = 256;
const LZW_END: usize = 257;
const LZW_FIRST: usize = 258;

/// libtiff's LZW string table: each entry is a string, as its last byte, its
/// first byte, its length and the entry for the rest.
struct LzwTable {
    next: Vec<u16>,
    length: Vec<u16>,
    value: Vec<u8>,
    first: Vec<u8>,
}

impl LzwTable {
    fn new() -> Self {
        let mut table = LzwTable {
            next: vec![0; LZW_TABLE],
            length: vec![0; LZW_TABLE],
            value: vec![0; LZW_TABLE],
            first: vec![0; LZW_TABLE],
        };
        for code in 0..256 {
            table.length[code] = 1;
            table.value[code] = code as u8;
            table.first[code] = code as u8;
        }
        table
    }

    /// Add the string `prefix` then `value` at `at`.
    fn add(&mut self, at: usize, prefix: usize, value: u8) {
        self.next[at] = prefix as u16;
        self.first[at] = self.first[prefix];
        self.length[at] = self.length[prefix] + 1;
        self.value[at] = value;
    }

    /// Write the start of `code`'s string that fits in `out`; returns how
    /// many bytes it wrote.
    fn emit(&self, code: usize, out: &mut [u8]) -> usize {
        let length = usize::from(self.length[code]);
        let n = length.min(out.len());
        let mut at = code;
        for _ in n..length {
            at = usize::from(self.next[at]);
        }
        for slot in out[..n].iter_mut().rev() {
            *slot = self.value[at];
            at = usize::from(self.next[at]);
        }
        n
    }
}

/// `LZWDecode`.
fn lzw_new(src: &[u8], size: usize, out: &mut Vec<u8>) -> Result<(), &'static str> {
    let mut table = LzwTable::new();
    // Bits waiting to be read sit at the bottom of `acc`, the first one
    // highest.
    let (mut acc, mut held, mut next) = (0u64, 0u32, 0usize);
    let mut read = |bits: u32| -> Result<usize, &'static str> {
        while held <= 56 && next < src.len() {
            acc = acc << 8 | u64::from(src[next]);
            held += 8;
            next += 1;
        }
        if held < bits {
            return Err("strip not terminated with an end code");
        }
        held -= bits;
        Ok((acc >> held) as usize & ((1 << bits) - 1))
    };
    // libtiff starts with no table: anything but a clear code is an error.
    let mut free: Option<usize> = None;
    let mut bits = 9u32;
    let mut max_code = (1usize << bits) - 2;
    let mut old = 0usize;
    // A new entry at `free`, with the code size growing one entry early.
    let grow = |free: &mut Option<usize>, bits: &mut u32, max_code: &mut usize| {
        let next = free.expect("an entry was added") + 1;
        *free = Some(next);
        if next > *max_code {
            *bits = (*bits + 1).min(12);
            *max_code = (1usize << *bits) - 2;
            if next >= LZW_TABLE {
                *free = None;
            }
        }
    };
    while out.len() < size {
        let code = read(bits)?;
        if code == LZW_CLEAR {
            free = Some(LZW_FIRST);
            bits = 9;
            max_code = (1 << bits) - 2;
            let mut code = LZW_CLEAR;
            while code == LZW_CLEAR {
                code = read(bits)?;
            }
            if code == LZW_END {
                break;
            }
            if code > LZW_END {
                return Err("using code not yet in table");
            }
            room(out, 1, size)?;
            out.push(code as u8);
            old = code;
        } else if code == LZW_END {
            break;
        } else if code < 256 {
            let Some(slot) = free else {
                return Err("using code not yet in table");
            };
            table.add(slot, old, code as u8);
            grow(&mut free, &mut bits, &mut max_code);
            old = code;
            room(out, 1, size)?;
            out.push(code as u8);
        } else {
            let Some(slot) = free.filter(|&slot| code <= slot) else {
                return Err("using code not yet in table");
            };
            let value = if code == slot {
                table.first[old]
            } else {
                table.first[code]
            };
            table.add(slot, old, value);
            grow(&mut free, &mut bits, &mut max_code);
            old = code;
            put_string(&table, code, size, out)?;
        }
    }
    if out.len() < size {
        return Err("not enough data");
    }
    Ok(())
}

/// `LZWDecodeCompat`, for old LSB-first files.
fn lzw_old(src: &[u8], size: usize, out: &mut Vec<u8>) -> Result<(), &'static str> {
    let mut table = LzwTable::new();
    // Bits waiting to be read sit at the bottom of `acc`, the first one
    // lowest. Running out of bits reads as an end code.
    let (mut acc, mut held, mut next) = (0u64, 0u32, 0usize);
    let mut read = |bits: u32| -> usize {
        while held <= 56 && next < src.len() {
            acc |= u64::from(src[next]) << held;
            held += 8;
            next += 1;
        }
        if held < bits {
            return LZW_END;
        }
        let code = acc as usize & ((1 << bits) - 1);
        acc >>= bits;
        held -= bits;
        code
    };
    let mut free: Option<usize> = None;
    let mut bits = 9u32;
    let mut max_code = (1usize << bits) - 1;
    let mut old = 0usize;
    // Entries from LZW_FIRST up to this one may be set. libtiff clears the
    // whole table at a clear code; clearing what was set is the same, and a
    // stream of clear codes then costs no more than its bytes.
    let mut used = LZW_FIRST;
    while out.len() < size {
        let mut code = read(bits);
        if code == LZW_END {
            break;
        }
        if code == LZW_CLEAR {
            while code == LZW_CLEAR {
                free = Some(LZW_FIRST);
                table.length[LZW_FIRST..used].fill(0);
                used = LZW_FIRST;
                bits = 9;
                max_code = (1 << bits) - 1;
                code = read(bits);
            }
            if code == LZW_END {
                break;
            }
            if code > LZW_CLEAR {
                return Err("corrupted LZW table");
            }
            room(out, 1, size)?;
            out.push(code as u8);
            old = code;
            continue;
        }
        let Some(slot) = free.filter(|&slot| slot < LZW_TABLE) else {
            return Err("corrupted LZW table");
        };
        let value = if code < slot {
            table.first[code]
        } else {
            table.first[old]
        };
        table.add(slot, old, value);
        used = used.max(slot + 1);
        free = Some(slot + 1);
        if slot + 1 > max_code {
            bits = (bits + 1).min(12);
            max_code = (1 << bits) - 1;
        }
        old = code;
        if code >= 256 {
            if table.length[code] == 0 {
                return Err("wrong length of decoded string");
            }
            put_string(&table, code, size, out)?;
        } else {
            room(out, 1, size)?;
            out.push(code as u8);
        }
    }
    if out.len() < size {
        return Err("not enough data");
    }
    Ok(())
}

/// libtiff's Deflate through zlib-ng, which inflates until the strip is
/// full and then goes on through the input it has: an end-of-block code, the
/// next block's header, the checksum, which must be right. It stops at the
/// next literal or match, or where the input ends. miniz writing into one
/// spare byte past the strip stops at the same points. miniz checks a
/// match's distance as it reads it, where zlib-ng does not, so a failure
/// past a full strip is not counted.
fn deflate(src: &[u8], size: usize, out: &mut Vec<u8>) -> Result<(), DecodeError> {
    use miniz_oxide::inflate::TINFLStatus;
    use miniz_oxide::inflate::core::inflate_flags::{
        TINFL_FLAG_COMPUTE_ADLER32, TINFL_FLAG_PARSE_ZLIB_HEADER,
        TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF,
    };
    use miniz_oxide::inflate::core::{DecompressorOxide, decompress};

    let mut state = Box::<DecompressorOxide>::default();
    let flags = TINFL_FLAG_PARSE_ZLIB_HEADER
        | TINFL_FLAG_COMPUTE_ADLER32
        | TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF;
    // The buffer starts small and grows with the output, to one byte past
    // the strip: a strip's tags may declare far more than its data holds.
    let limit = size + 1;
    let (mut read, mut written) = (0, 0);
    let status = loop {
        let grow = out.len().max(1 << 16).min(limit - out.len());
        out.try_reserve_exact(grow)
            .map_err(|e| DecodeError::OutOfMemory(format!("Deflate: {size} bytes: {e}")))?;
        out.resize(out.len() + grow, 0);
        let (status, used, wrote) = decompress(&mut state, &src[read..], out, written, flags);
        read += used;
        written += wrote;
        if status != TINFLStatus::HasMoreOutput || out.len() == limit {
            break status;
        }
    };
    out.truncate(size.min(written));
    match status {
        // The stream ended exactly where the strip did, so zlib-ng read the
        // checksum. Had it held more, zlib-ng would have stopped there.
        TINFLStatus::Adler32Mismatch if written == size => {
            Err(corrupt("Deflate: incorrect data check"))
        }
        _ if written >= size => Ok(()),
        // The input ended first.
        TINFLStatus::Done | TINFLStatus::NeedsMoreInput | TINFLStatus::FailedCannotMakeProgress => {
            Err(corrupt("Deflate: not enough data"))
        }
        other => Err(corrupt(format!("Deflate: {other:?}"))),
    }
}

/// libtiff's PackBits.
fn packbits(src: &[u8], size: usize, out: &mut Vec<u8>) -> Result<(), DecodeError> {
    let mut i = 0;
    while i < src.len() && out.len() < size {
        let n = src[i] as i8;
        i += 1;
        let room = size - out.len();
        if n == -128 {
            continue;
        }
        if n < 0 {
            let Some(&b) = src.get(i) else { break };
            i += 1;
            let count = (1 - isize::from(n)) as usize;
            out.extend(std::iter::repeat_n(b, count.min(room)));
        } else {
            let count = usize::from(n as u8) + 1;
            let take = count.min(room).min(src.len() - i);
            out.extend_from_slice(&src[i..i + take]);
            i += count;
        }
    }
    if out.len() < size {
        return Err(corrupt("PackBits: not enough data"));
    }
    Ok(())
}

/// One strip or tile of a JPEG-compressed TIFF: the shared tables, then the
/// strip's own stream, decoded to RGB as libjpeg does, or to grey.
fn jpeg(
    tables: Option<&[u8]>,
    src: &[u8],
    (width, rows): (usize, usize),
    last_strip: bool,
    picture: usize,
    colour: JpegColour,
    out: &mut Vec<u8>,
) -> Result<(), DecodeError> {
    let stream: Vec<u8>;
    let bytes = match tables {
        // The tables end with EOI and the strip starts with SOI; one of each
        // goes, as libtiff feeds the two to libjpeg.
        Some(tables) if tables.len() >= 4 && src.len() >= 2 => {
            stream = [&tables[..tables.len() - 2], &src[2..]].concat();
            &stream[..]
        }
        _ => src,
    };
    // libtiff's JPEGPreDecode: the stream must be the strip's or tile's size,
    // except that a last strip may hold more rows. It is checked from the
    // frame header, before anything is decoded.
    let (stream_width, stream_height) = jpeg_size(bytes)?;
    let fits =
        stream_width == width && (stream_height == rows || (last_strip && stream_height > rows));
    if !fits {
        return Err(corrupt(format!(
            "improper JPEG strip or tile size: expected {width}x{rows}, got \
             {stream_width}x{stream_height}"
        )));
    }
    // libjpeg stops at the rows the last strip needs; this decodes them
    // all, so a last strip far taller than the picture counts against it.
    within_budget(
        stream_width.saturating_mul(stream_height).saturating_mul(3),
        picture,
    )?;
    let image = match colour {
        JpegColour::AsStored => {
            // libtiff hands libjpeg's raw-data interface a subsampled RGB
            // picture, which Pillow then reads as whole rows.
            if !jpeg_is_unsampled(bytes) {
                return Err(unsupported("subsampled JPEG-compressed RGB TIFF"));
            }
            decode_jpeg_unconverted(bytes)?
        }
        JpegColour::Convert | JpegColour::Grey => decode_jpeg(bytes)?,
    };
    if (image.width(), image.height()) != (stream_width, stream_height) {
        return Err(corrupt(
            "the JPEG stream's size changed while it was decoded",
        ));
    }
    for y in 0..rows {
        let row = image.row(y);
        if colour == JpegColour::Grey {
            // Grey comes back as RGB with three equal samples.
            out.extend(row.chunks_exact(3).map(|p| p[0]));
        } else {
            out.extend_from_slice(row);
        }
    }
    Ok(())
}

/// Whether every component of the JPEG's frame has sampling factors of 1.
fn jpeg_is_unsampled(data: &[u8]) -> bool {
    let mut at = 2; // after SOI
    while at + 4 <= data.len() {
        if data[at] != 0xFF {
            return false;
        }
        match data[at + 1] {
            0xFF => at += 1,
            0x01 | 0xD0..=0xD8 => at += 2,
            0xC0..=0xC3 | 0xC5..=0xC7 | 0xC9..=0xCB | 0xCD..=0xCF => {
                let Some(&count) = data.get(at + 9) else {
                    return false;
                };
                return (0..usize::from(count))
                    .all(|i| data.get(at + 10 + i * 3 + 1) == Some(&0x11));
            }
            _ => at += 2 + usize::from(u16::from_be_bytes([data[at + 2], data[at + 3]])),
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Nine-bit codes, MSB first, as the current LZW writes them before its
    /// code size grows.
    fn codes(list: &[u16]) -> Vec<u8> {
        let (mut out, mut held, mut count) = (Vec::new(), 0u32, 0u32);
        for &code in list {
            held = held << 9 | u32::from(code);
            count += 9;
            while count >= 8 {
                count -= 8;
                out.push((held >> count) as u8);
            }
        }
        if count > 0 {
            out.push((held << (8 - count)) as u8);
        }
        out
    }

    fn decode(stream: &[u8], size: usize) -> Result<Vec<u8>, DecodeError> {
        let mut out = Vec::new();
        lzw(stream, size, &mut out).map(|()| out)
    }

    #[test]
    fn lzw_decodes_literals_and_the_strings_they_make() {
        // 258 is "ab", made by reading b after a.
        let stream = codes(&[256, 97, 98, 258, 257]);
        assert_eq!(decode(&stream, 4).unwrap(), b"abab");
    }

    #[test]
    fn lzw_must_start_with_a_clear_code() {
        assert!(decode(&codes(&[97, 98, 257]), 2).is_err());
    }

    #[test]
    fn lzw_ending_before_the_strip_is_full_is_an_error() {
        assert!(decode(&codes(&[256, 97, 257]), 2).is_err());
        assert!(decode(&codes(&[256, 97]), 2).is_err());
    }

    #[test]
    fn lzw_stops_reading_once_the_strip_is_full() {
        // A code not yet in the table after the strip is full is never read.
        assert_eq!(decode(&codes(&[256, 97, 98, 400]), 2).unwrap(), b"ab");
    }

    #[test]
    fn lzw_cuts_a_string_longer_than_the_space_left() {
        assert_eq!(decode(&codes(&[256, 97, 98, 258]), 3).unwrap(), b"aba");
    }

    /// Nine-bit codes, LSB first, as the old LZW writes them.
    fn old_codes(list: &[u32]) -> Vec<u8> {
        let (mut out, mut held, mut count) = (Vec::new(), 0u32, 0u32);
        for &code in list {
            held |= code << count;
            count += 9;
            while count >= 8 {
                out.push(held as u8);
                held >>= 8;
                count -= 8;
            }
        }
        out.push(held as u8);
        out
    }

    #[test]
    fn old_style_lzw_is_read_least_significant_bit_first() {
        // The same codes as the first test, LSB first: libtiff recognises
        // the form by a first byte of 0 and the low bit of the second set.
        let out = old_codes(&[256, 97, 98, 258, 257]);
        assert_eq!(out[..2], [0, 0xC3]);
        assert_eq!(decode(&out, 4).unwrap(), b"abab");
    }

    #[test]
    fn old_style_lzw_forgets_its_strings_at_a_clear_code() {
        // 259 is "bc" until the clear code; after it, it is undefined.
        let kept = old_codes(&[256, 97, 98, 99, 97, 259]);
        assert_eq!(decode(&kept, 6).unwrap(), b"abcabc");
        let cleared = old_codes(&[256, 97, 98, 99, 256, 97, 259]);
        assert!(decode(&cleared, 6).is_err());
    }

    #[test]
    fn a_code_never_defined_is_an_error_in_either_form() {
        assert!(lzw_new(&codes(&[256, 97, 300]), 4, &mut Vec::new()).is_err());
        assert!(lzw_old(&[0, 0x03, 0xFF, 0xFF, 0xFF], 4, &mut Vec::new()).is_err());
    }

    #[test]
    fn a_strip_declared_huge_takes_only_the_memory_its_data_fills() {
        let mut out = Vec::new();
        let stream = codes(&[256, 97, 98, 257]);
        assert!(lzw(&stream, 1 << 31, &mut out).is_err());
        assert!(
            out.capacity() <= 1 << 16,
            "{} bytes reserved",
            out.capacity()
        );

        let mut out = Vec::new();
        assert!(deflate(&[0x78, 0x9C, 0x03, 0x00], 1 << 31, &mut out).is_err());
        assert!(
            out.capacity() <= 1 << 16,
            "{} bytes reserved",
            out.capacity()
        );
    }

    #[test]
    fn deflate_reads_a_strip_larger_than_its_first_buffer() {
        let data = vec![7u8; 300_000];
        let stream = miniz_oxide::deflate::compress_to_vec_zlib(&data, 6);
        let mut out = Vec::new();
        deflate(&stream, data.len(), &mut out).unwrap();
        assert_eq!(out, data);
        // A strip one byte shorter than the stream: the stream goes on past
        // it, so zlib never reaches the checksum.
        let mut out = Vec::new();
        deflate(&stream, data.len() - 1, &mut out).unwrap();
        assert_eq!(out.len(), data.len() - 1);
    }

    #[test]
    fn tiles_far_larger_than_the_picture_are_refused() {
        assert!(within_budget(256 << 20, 1).is_ok());
        assert!(within_budget((256 << 20) + 1, 1).is_err());
        assert!(within_budget(4 << 30, 1 << 30).is_ok());
        assert!(within_budget((4 << 30) + 1, 1 << 30).is_err());
    }

    #[test]
    fn packbits_repeats_and_copies() {
        let mut out = Vec::new();
        packbits(&[0xFE, 7, 1, 8, 9], 5, &mut out).unwrap();
        assert_eq!(out, [7, 7, 7, 8, 9]);
    }
}
