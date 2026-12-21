//! Decoding JPEG, PNG and WebP to the RGB pixels Pillow gives.
//!
//! The backend opens a picture with Pillow and calls `convert("RGB")`. Every
//! stored vector and tag came from those bytes, so the decoders here must
//! give the same ones:
//!
//! - JPEG: `zune-jpeg`, which reproduces libjpeg-turbo's integer IDCT and
//!   fancy upsampling, the decoder Pillow's wheels ship. CMYK and greyscale
//!   come out as Pillow converts them.
//! - PNG: the `png` crate. PNG is lossless, so only Pillow's conversions
//!   matter: palette lookup, alpha dropped, low bit depths scaled, 16-bit
//!   colour cut to its high byte, and 16-bit grey clipped at 255, as Pillow's
//!   `I;16` to `RGB` conversion does.
//! - WebP: `image-webp`, which reproduces libwebp's lossy decoding including
//!   its fancy upsampling.
//!
//! `tests/test_parity.py` compares every byte with Pillow.
//!
//! Only the first frame of an animation is decoded. The backend reads
//! animations through its video path instead.

use std::fmt;
use std::fs::File;
use std::io::{self, Cursor, Read};
use std::path::Path;

use crate::exif;
use crate::image::{ImageError, check_size};
use crate::{Image, orient};

/// Why a picture could not be decoded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DecodeError {
    /// Not a JPEG, PNG or WebP.
    Format,
    /// The file is damaged or truncated; the decoder's message.
    Corrupt(String),
    /// The picture is too large to decode.
    Image(ImageError),
    /// The memory for the pixels could not be allocated.
    OutOfMemory(String),
}

impl fmt::Display for DecodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            DecodeError::Format => write!(f, "not a JPEG, PNG or WebP picture"),
            DecodeError::Corrupt(message) => write!(f, "the picture does not decode: {message}"),
            DecodeError::Image(error) => error.fmt(f),
            DecodeError::OutOfMemory(message) => write!(f, "out of memory: {message}"),
        }
    }
}

impl std::error::Error for DecodeError {}

impl From<ImageError> for DecodeError {
    fn from(error: ImageError) -> Self {
        DecodeError::Image(error)
    }
}

/// The largest file [`read_file`] reads: 1 GiB. A picture under
/// [`crate::image::MAX_PIXELS`] compresses far below that, unless it is
/// stored without compression on purpose.
pub const MAX_FILE_BYTES: u64 = 1 << 30;

/// Read a picture file whole, refusing anything but a regular file and
/// files over [`MAX_FILE_BYTES`].
///
/// `std::fs::read` would read `/dev/zero` until memory runs out, and a huge
/// file whole even though the picture in it is small.
///
/// # Errors
///
/// The I/O error, `InvalidInput` for a directory, device or pipe, and
/// `FileTooLarge` for a file over the limit.
pub fn read_file(path: &Path) -> io::Result<Vec<u8>> {
    let not_a_file = || {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("{} is not a regular file", path.display()),
        )
    };
    // Checked before opening too: opening a named pipe waits for a writer.
    if !std::fs::metadata(path)?.is_file() {
        return Err(not_a_file());
    }
    let file = File::open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(not_a_file());
    }
    let too_large = || {
        io::Error::new(
            io::ErrorKind::FileTooLarge,
            format!("{} is larger than {MAX_FILE_BYTES} bytes", path.display()),
        )
    };
    if metadata.len() > MAX_FILE_BYTES {
        return Err(too_large());
    }
    let mut bytes = Vec::new();
    bytes
        .try_reserve_exact(metadata.len() as usize)
        .map_err(|e| io::Error::new(io::ErrorKind::OutOfMemory, e))?;
    // The file can grow after the check; read one byte past the limit to
    // see that.
    file.take(MAX_FILE_BYTES + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_FILE_BYTES {
        return Err(too_large());
    }
    Ok(bytes)
}

/// A zeroed buffer of `len` bytes, or an error instead of the abort a
/// failed `vec![0; len]` gives.
fn zeroed(len: usize) -> Result<Vec<u8>, DecodeError> {
    let mut buffer = with_capacity(len)?;
    buffer.resize(len, 0);
    Ok(buffer)
}

/// An empty buffer with room for `len` bytes, or an error instead of an
/// abort.
pub(crate) fn with_capacity(len: usize) -> Result<Vec<u8>, DecodeError> {
    let mut buffer = Vec::new();
    buffer
        .try_reserve_exact(len)
        .map_err(|e| DecodeError::OutOfMemory(format!("{len} bytes: {e}")))?;
    Ok(buffer)
}

/// Check that `len` more bytes of memory can be had, by reserving them and
/// giving them back.
///
/// The JPEG and WebP decoders allocate their own working memory, and a
/// failed allocation there ends the process. Asking first turns the usual
/// case, a picture too large for the memory that is left, into
/// [`DecodeError::OutOfMemory`]. It is a check, not a guarantee: memory
/// another thread takes between the check and the decoder's allocation can
/// still end the process.
fn ensure_free(len: usize, what: &str) -> Result<(), DecodeError> {
    with_capacity(len).map_err(|e| match e {
        DecodeError::OutOfMemory(message) => DecodeError::OutOfMemory(format!("{what}: {message}")),
        other => other,
    })?;
    Ok(())
}

/// Bytes a decoder may need beyond the output: `bytes_per_pixel` for each
/// of `width * height` pixels, rounded up to whole 16-pixel blocks.
fn working_memory(width: usize, height: usize, bytes_per_pixel: usize) -> usize {
    width
        .next_multiple_of(16)
        .saturating_mul(height.next_multiple_of(16))
        .saturating_mul(bytes_per_pixel)
}

/// A picture's file format.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Format {
    /// JPEG, including MPO, whose first frame is a JPEG.
    Jpeg,
    /// PNG; for APNG, the default image.
    Png,
    /// WebP; for an animation, the first frame.
    Webp,
}

/// A decoded picture: its RGB pixels as stored, and the EXIF orientation
/// the backend would turn it by.
#[derive(Debug, Clone)]
pub struct Decoded {
    /// The pixels as `Image.open(path).convert("RGB")` gives them.
    pub image: Image,
    /// 1 to 8; see [`crate::exif`].
    pub orientation: u16,
    /// The file's format.
    pub format: Format,
}

impl Decoded {
    /// The picture turned upright, as the backend's `exif_transposed(...)
    /// .convert("RGB")` gives it.
    ///
    /// # Errors
    ///
    /// [`DecodeError::OutOfMemory`] when there is no memory for the turned
    /// copy.
    pub fn upright(self) -> Result<Image, DecodeError> {
        if self.orientation == 1 {
            return Ok(self.image);
        }
        let buffer = with_capacity(self.image.data().len())?;
        Ok(
            orient::exif_transpose_into(&self.image, self.orientation, buffer)
                .expect("the orientation is always 1 to 8"),
        )
    }
}

/// The format `data` starts with, if it is one this module decodes.
pub fn sniff(data: &[u8]) -> Option<Format> {
    if data.starts_with(&[0xFF, 0xD8, 0xFF]) {
        Some(Format::Jpeg)
    } else if data.starts_with(b"\x89PNG\r\n\x1a\n") {
        Some(Format::Png)
    } else if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        Some(Format::Webp)
    } else {
        None
    }
}

/// Decode a JPEG, PNG or WebP file's bytes to RGB, as Pillow does.
///
/// # Errors
///
/// [`DecodeError::Format`] for any other format, [`DecodeError::Corrupt`]
/// for a damaged file, and [`DecodeError::Image`] for a picture over
/// [`crate::image::MAX_PIXELS`], which Pillow refuses as a decompression
/// bomb. The size is checked from the header, before the pixels are
/// allocated.
pub fn decode(data: &[u8]) -> Result<Decoded, DecodeError> {
    let format = sniff(data).ok_or(DecodeError::Format)?;
    let (image, meta) = match format {
        Format::Jpeg => (decode_jpeg(data)?, exif::jpeg_metadata(data)),
        Format::Png => (
            decode_png(data)?,
            exif::png_metadata(data).map_err(corrupt)?,
        ),
        Format::Webp => (decode_webp(data)?, exif::webp_metadata(data)),
    };
    Ok(Decoded {
        image,
        orientation: meta.orientation(),
        format,
    })
}

fn corrupt(error: impl fmt::Display) -> DecodeError {
    DecodeError::Corrupt(error.to_string())
}

fn decode_jpeg(data: &[u8]) -> Result<Image, DecodeError> {
    match decode_jpeg_with(data, true) {
        Ok(image) => Ok(image),
        // libjpeg-turbo carries on past damaged scan data with a warning,
        // which Pillow ignores, so such a picture opens there. It refuses a
        // file that ends before the decoder is done. A complete file reaches
        // its end-of-image marker; a truncated one does not.
        Err(strict_error) if ends_after_scan(data) => {
            decode_jpeg_with(data, false).map_err(|_| strict_error)
        }
        Err(strict_error) => Err(strict_error),
    }
}

fn decode_jpeg_with(data: &[u8], strict: bool) -> Result<Image, DecodeError> {
    use zune_jpeg::JpegDecoder;
    use zune_jpeg::zune_core::colorspace::ColorSpace;
    use zune_jpeg::zune_core::options::DecoderOptions;

    let options = DecoderOptions::default()
        .jpeg_set_out_colorspace(ColorSpace::RGB)
        // JPEG's own limit; the pixel count is checked below.
        .set_max_width(usize::from(u16::MAX))
        .set_max_height(usize::from(u16::MAX))
        .set_strict_mode(strict);
    let mut decoder = JpegDecoder::new_with_options(Cursor::new(data), options);
    decoder.decode_headers().map_err(corrupt)?;
    let (width, height) = decoder
        .dimensions()
        .ok_or_else(|| corrupt("no frame header"))?;
    check_size(width, height)?;
    let size = decoder
        .output_buffer_size()
        .ok_or_else(|| corrupt("the picture is too large"))?;
    let mut pixels = zeroed(size)?;
    // A progressive picture is held as 16-bit coefficients for each
    // component until its last scan. A baseline one needs a row of blocks.
    let info = decoder.info().ok_or_else(|| corrupt("no frame header"))?;
    if info.sof.is_progressive() {
        let components = usize::from(info.components);
        ensure_free(
            working_memory(width, height, 2 * components),
            "a progressive JPEG's coefficients",
        )?;
    }
    decoder.decode_into(&mut pixels).map_err(corrupt)?;
    Ok(Image::new(width, height, 3, pixels)?)
}

/// Whether an end-of-image marker follows the first scan. In scan data a
/// 0xFF byte is always followed by 0x00 or a marker, so `FF D9` there is the
/// end of the image. The scan is found by walking the segments, because an
/// EXIF thumbnail inside APP1 has a scan and an end marker of its own.
fn ends_after_scan(data: &[u8]) -> bool {
    let mut at = 2; // after SOI
    while at + 4 <= data.len() {
        if data[at] != 0xFF {
            return false;
        }
        match data[at + 1] {
            0xFF => at += 1, // fill byte
            0xDA => return data[at..].windows(2).any(|w| w == [0xFF, 0xD9]),
            0x01 | 0xD0..=0xD8 => at += 2,
            0xD9 => return false,
            _ => at += 2 + usize::from(u16::from_be_bytes([data[at + 2], data[at + 3]])),
        }
    }
    false
}

fn decode_png(data: &[u8]) -> Result<Image, DecodeError> {
    use png::{BitDepth, ColorType, Transformations};

    // The default limit of 64 MiB bounds what the decoder allocates for
    // itself: chunk data and one row. The pixel buffer is ours, sized from
    // the header after `check_size`.
    let mut decoder = png::Decoder::new(Cursor::new(data));
    // Palette, low bit depths and tRNS expanded to 8 bits; 16 bits kept,
    // because Pillow treats 16-bit grey unlike the other 16-bit types.
    decoder.set_transformations(Transformations::EXPAND);
    decoder.set_ignore_text_chunk(true);
    // `convert("RGB")` does not apply the ICC profile, and unpacking it
    // costs memory a small file can make huge.
    decoder.set_ignore_iccp_chunk(true);
    let header = decoder.read_header_info().map_err(corrupt)?;
    let (width, height) = (header.width as usize, header.height as usize);
    let stored = header.color_type;
    check_size(width, height)?;
    let mut reader = decoder.read_info().map_err(corrupt)?;
    let mut buffer = zeroed(
        reader
            .output_buffer_size()
            .ok_or_else(|| corrupt("the picture is too large"))?,
    )?;
    let (color_type, bit_depth) = reader.output_color_type();
    read_rows(
        &mut reader,
        &mut buffer,
        width,
        height,
        color_type,
        bit_depth,
    )?;
    let channels = color_type.samples();
    let wide = bit_depth == BitDepth::Sixteen;
    let bytes_per_sample = if wide { 2 } else { 1 };

    let mut rgb = with_capacity(width * height * 3)?;
    for pixel in buffer.chunks_exact(channels * bytes_per_sample) {
        // Sample `i`: its high byte for 16 bits, as Pillow's `;16B` unpackers
        // take it.
        let sample = |i: usize| pixel[i * bytes_per_sample];
        match (stored, channels) {
            // 16-bit grey opens as mode I;16 (with or without tRNS, which
            // EXPAND turns into an alpha channel), and I;16 to RGB clips.
            (ColorType::Grayscale, _) if wide => {
                let v = u16::from_be_bytes([pixel[0], pixel[1]]).min(255) as u8;
                rgb.extend([v, v, v]);
            }
            (_, 1 | 2) => {
                let v = sample(0);
                rgb.extend([v, v, v]);
            }
            (_, 3 | 4) => rgb.extend([sample(0), sample(1), sample(2)]),
            _ => return Err(corrupt(format!("{channels} channels after expansion"))),
        }
    }
    Ok(Image::new(width, height, 3, rgb)?)
}

/// Read every row of the image into `buffer`, and stop there.
///
/// Pillow stops reading once the last row is filled, so it opens a file
/// whose end is cut off after that: the zlib checksum, the last chunk's CRC
/// and the `IEND` chunk. `Reader::next_frame` fails on such a file.
fn read_rows(
    reader: &mut png::Reader<Cursor<&[u8]>>,
    buffer: &mut [u8],
    width: usize,
    height: usize,
    color_type: png::ColorType,
    bit_depth: png::BitDepth,
) -> Result<(), DecodeError> {
    use png::InterlaceInfo;

    let bits_per_pixel = color_type.samples() * bit_depth as usize;
    let stride = reader
        .output_line_size(width as u32)
        .ok_or_else(|| corrupt("the picture is too large"))?;
    if buffer.len() < stride * height {
        return Err(corrupt("the row size does not match the image size"));
    }
    let interlaced = reader.info().interlaced;
    let mut row = vec![0; stride];
    for y in 0..row_count(width, height, interlaced) {
        match reader.read_row(&mut row).map_err(corrupt)? {
            // Rows without interlacing come in order.
            Some(InterlaceInfo::Null(_)) => {
                buffer[y * stride..(y + 1) * stride].copy_from_slice(&row);
            }
            // The pass's own width bounds what is read from `row`.
            Some(InterlaceInfo::Adam7(info)) => {
                png::expand_interlaced_row(buffer, stride, &row, &info, bits_per_pixel as u8);
            }
            None => return Err(corrupt("fewer rows than the header gives")),
        }
    }
    // Read on to the end of the pixel data, which checks the last chunk's
    // CRC: damaged pixel data is refused, as Pillow's zlib refuses it. A file
    // that simply ends is accepted, as Pillow accepts it.
    match reader.read_row(&mut row) {
        Ok(_) => Ok(()),
        Err(png::DecodingError::IoError(e)) if e.kind() == std::io::ErrorKind::UnexpectedEof => {
            Ok(())
        }
        Err(e) => Err(corrupt(e)),
    }
}

/// The rows a PNG holds: `height`, or for Adam7 the rows of its seven
/// passes, leaving out passes with no pixels as the decoder does.
fn row_count(width: usize, height: usize, interlaced: bool) -> usize {
    if !interlaced {
        return height;
    }
    const PASSES: [(usize, usize, usize, usize); 7] = [
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    ];
    PASSES
        .iter()
        .map(|&(x0, y0, dx, dy)| {
            let columns = width.saturating_sub(x0).div_ceil(dx);
            let rows = height.saturating_sub(y0).div_ceil(dy);
            if columns == 0 { 0 } else { rows }
        })
        .sum()
}

fn decode_webp(data: &[u8]) -> Result<Image, DecodeError> {
    let mut decoder = image_webp::WebPDecoder::new(Cursor::new(data)).map_err(corrupt)?;
    let (width, height) = decoder.dimensions();
    let (width, height) = (width as usize, height as usize);
    check_size(width, height)?;
    let size = decoder
        .output_buffer_size()
        .ok_or_else(|| corrupt("the picture is too large"))?;
    let mut buffer = zeroed(size)?;
    // Lossless decoding keeps its own copy of the pixels and of each
    // transform's output, and an animation a canvas and a frame: up to
    // eight bytes a pixel. Lossy decoding keeps its planes and the alpha.
    let lossy = decoder.is_lossy() && !decoder.is_animated();
    ensure_free(
        working_memory(width, height, if lossy { 4 } else { 8 }),
        "the WebP decoder's working memory",
    )?;
    decoder.read_image(&mut buffer).map_err(corrupt)?;
    if decoder.has_alpha() {
        let mut rgb = with_capacity(width * height * 3)?;
        rgb.extend(buffer.chunks_exact(4).flat_map(|p| [p[0], p[1], p[2]]));
        Ok(Image::new(width, height, 3, rgb)?)
    } else {
        Ok(Image::new(width, height, 3, buffer)?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn other_formats_are_refused_by_name() {
        assert_eq!(decode(b"GIF89a....").unwrap_err(), DecodeError::Format);
        assert_eq!(decode(b"").unwrap_err(), DecodeError::Format);
    }

    #[test]
    fn a_truncated_file_is_an_error_not_a_picture() {
        // A tiny valid PNG, cut before its pixel data ends.
        let png: &[u8] = &[
            0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48,
            0x44, 0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x02, 0x00, 0x00,
            0x00, 0x90, 0x77, 0x53, 0xDE,
        ];
        assert!(matches!(decode(png), Err(DecodeError::Corrupt(_))));
    }
}
