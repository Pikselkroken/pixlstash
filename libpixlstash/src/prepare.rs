//! What the image embedding task makes from each picture, from one decode:
//! CLIP's input and the perceptual hash (dHash).
//!
//! The task reads a picture as `exif_transposed(Image.open(path))
//! .convert("RGB")`, turned upright as it is shown, and makes both from that
//! one frame:
//!
//! - the dHash, `ImageEmbeddingTask._compute_dhash`: the frame as grey
//!   (`convert("L")`), a LANCZOS resize to 9 by 8, and one bit per pair of
//!   neighbours in a row, set where the right one is brighter, written as 16
//!   hex digits;
//! - CLIP's input, as [`preprocess::clip_preprocess`] makes it.
//!
//! Video frames, which the task reads with OpenCV, go through [`clip_prepare`]
//! as RGB pixels.

use std::fmt;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use crate::batch::{panic_message, parallel_map};
use crate::decode::{self, DecodeError};
use crate::image::{Image, ImageError, ImageView};
use crate::pillow::{self, Filter};
use crate::preprocess;

/// The side of the dHash: 8 by 8 bits, from a 9 by 8 grey picture.
pub const DHASH_SIZE: usize = 8;

/// Why one picture was not prepared.
#[derive(Debug)]
pub enum PrepareError {
    /// The file could not be read.
    Read(io::Error),
    /// The file is not a picture this crate decodes, is damaged, or there is
    /// no memory for it.
    Decode(DecodeError),
    /// The picture could not be resized.
    Image(ImageError),
    /// The batch was cancelled before this picture was started.
    Cancelled,
    /// A bug in this crate: the code for this picture panicked. The message
    /// is the panic's.
    Panic(String),
}

impl fmt::Display for PrepareError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PrepareError::Read(e) => write!(f, "the file cannot be read: {e}"),
            PrepareError::Decode(e) => e.fmt(f),
            PrepareError::Image(e) => e.fmt(f),
            PrepareError::Cancelled => f.write_str("the batch was cancelled"),
            PrepareError::Panic(message) => {
                write!(f, "libpixlstash failed on this picture: {message}")
            }
        }
    }
}

impl std::error::Error for PrepareError {}

impl From<io::Error> for PrepareError {
    fn from(e: io::Error) -> Self {
        PrepareError::Read(e)
    }
}

impl From<DecodeError> for PrepareError {
    fn from(e: DecodeError) -> Self {
        PrepareError::Decode(e)
    }
}

impl From<ImageError> for PrepareError {
    fn from(e: ImageError) -> Self {
        PrepareError::Image(e)
    }
}

/// One picture, prepared.
#[derive(Debug, Clone, PartialEq)]
pub struct ClipPrepared {
    /// CLIP's input: `3 * 224 * 224` values, channel by channel.
    pub input: Vec<f32>,
    /// The dHash, 16 lower-case hex digits.
    pub dhash: String,
}

/// The dHash of an RGB picture, as `ImageEmbeddingTask._compute_dhash`
/// makes it.
///
/// # Errors
///
/// [`ImageError::Channels`] for a picture that is not RGB, and
/// [`DecodeError::OutOfMemory`] when there is no memory for its grey copy.
pub fn dhash<'a>(picture: impl Into<ImageView<'a>>) -> Result<String, PrepareError> {
    let picture = picture.into();
    if picture.channels() != 3 {
        return Err(ImageError::Channels(picture.channels()).into());
    }
    let (width, height) = (picture.width(), picture.height());
    let mut grey = decode::with_capacity(width * height)?;
    for y in 0..height {
        pillow::rgb_row_to_grey(picture.row(y), &mut grey);
    }
    let grey = Image::from_parts(width, height, 1, grey);
    let small = pillow::resize(&grey, DHASH_SIZE + 1, DHASH_SIZE, Filter::Lanczos)?;
    drop(grey);
    let mut value = 0u64;
    for y in 0..DHASH_SIZE {
        let row = small.row(y);
        for x in 0..DHASH_SIZE {
            value = (value << 1) | u64::from(row[x + 1] > row[x]);
        }
    }
    Ok(format!("{value:016x}"))
}

/// CLIP's input and the dHash of an RGB picture.
///
/// # Errors
///
/// See [`dhash`].
pub fn clip_prepare<'a>(picture: impl Into<ImageView<'a>>) -> Result<ClipPrepared, PrepareError> {
    let picture = picture.into();
    let dhash = dhash(picture)?;
    let input = preprocess::clip_preprocess(picture, false)?;
    Ok(ClipPrepared { input, dhash })
}

/// [`clip_prepare`] for the picture in the file at `path`, turned upright by
/// its EXIF orientation, as the image embedding task reads it: a photo stored
/// on its side is embedded and hashed as it is shown.
///
/// # Errors
///
/// See [`PrepareError`].
pub fn clip_prepare_file(path: &Path) -> Result<ClipPrepared, PrepareError> {
    let bytes = decode::read_file(path)?;
    let decoded = decode::decode(&bytes)?;
    drop(bytes);
    clip_prepare(&decoded.upright()?)
}

/// [`clip_prepare_file`] for each of `paths`, `workers` pictures at a time,
/// in the order given. Once `cancel` is set, pictures not yet started are
/// [`PrepareError::Cancelled`]; those under way finish.
pub fn clip_prepare_files(
    paths: &[PathBuf],
    workers: usize,
    cancel: &AtomicBool,
) -> Vec<Result<ClipPrepared, PrepareError>> {
    parallel_map(paths.len(), workers, |i| {
        if cancel.load(Ordering::Relaxed) {
            return Err(PrepareError::Cancelled);
        }
        guarded(|| clip_prepare_file(&paths[i]))
    })
}

/// Run one picture's work, turning a panic into [`PrepareError::Panic`], so
/// a bug met on one picture fails that picture and not the whole batch.
pub(crate) fn guarded<T>(
    work: impl FnOnce() -> Result<T, PrepareError>,
) -> Result<T, PrepareError> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work))
        .unwrap_or_else(|payload| Err(PrepareError::Panic(panic_message(payload.as_ref()))))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn picture(width: usize, height: usize) -> Image {
        let data = (0..width * height * 3)
            .map(|i| ((i * 37 + i / 7) % 256) as u8)
            .collect();
        Image::new(width, height, 3, data).unwrap()
    }

    #[test]
    fn the_grey_conversion_is_pillows_rounded_luma() {
        let mut grey = Vec::new();
        pillow::rgb_row_to_grey(&[255, 255, 255, 0, 0, 0, 1, 2, 3, 200, 100, 50], &mut grey);
        // (r*19595 + g*38470 + b*7471 + 0x8000) >> 16
        assert_eq!(grey, [255, 0, 2, 124]);
    }

    #[test]
    fn a_flat_picture_hashes_to_zero_and_a_left_to_right_ramp_to_all_ones() {
        let flat = Image::filled(50, 40, 3, 90).unwrap();
        assert_eq!(dhash(&flat).unwrap(), "0000000000000000");
        let ramp: Vec<u8> = (0..40)
            .flat_map(|_| (0..90u32).flat_map(|x| [(x * 2) as u8; 3]))
            .collect();
        let ramp = Image::new(90, 40, 3, ramp).unwrap();
        assert_eq!(dhash(&ramp).unwrap(), "ffffffffffffffff");
    }

    #[test]
    fn only_rgb_is_hashed() {
        let grey = Image::filled(20, 20, 1, 7).unwrap();
        assert!(matches!(
            dhash(&grey),
            Err(PrepareError::Image(ImageError::Channels(1)))
        ));
    }

    #[test]
    fn a_cancelled_batch_starts_no_picture() {
        let cancel = AtomicBool::new(true);
        let paths = vec![PathBuf::from("/nonexistent/a.png"); 3];
        let results = clip_prepare_files(&paths, 2, &cancel);
        assert!(
            results
                .iter()
                .all(|r| matches!(r, Err(PrepareError::Cancelled)))
        );
    }

    #[test]
    fn a_picture_gives_its_input_and_hash() {
        let p = picture(301, 157);
        let prepared = clip_prepare(&p).unwrap();
        assert_eq!(prepared.input.len(), 3 * 224 * 224);
        assert_eq!(prepared.dhash.len(), 16);
        assert_eq!(
            prepared.input,
            preprocess::clip_preprocess(&p, false).unwrap()
        );
    }
}
