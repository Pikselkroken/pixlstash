//! Processing chains: a picture's file in, a model's answer out.
//!
//! Each chain does in Rust what a backend task does in Python, step for step,
//! so its answers match the ones already stored:
//!
//! - [`ClipImage`]: the image-embedding task. The file is decoded as stored,
//!   not turned upright (the task opens it with `Image.open(...).convert("RGB")`),
//!   preprocessed as `clip_service.preprocess_image` does, run through the
//!   CLIP visual model and scaled to unit length.
//!
//! Pictures are prepared on several threads at once, and take turns on the
//! model, whose runs ONNX Runtime spreads over its own threads.

use std::fmt;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering};

use crate::decode::{self, DecodeError};
use crate::image::{ImageError, ImageView};
use crate::preprocess::{self, CLIP_IMAGE_SIZE};
use crate::runtime::{Model, ModelError};

/// Why one picture got no answer.
#[derive(Debug)]
pub enum ChainError {
    /// The file could not be read.
    Read(io::Error),
    /// The file is not a picture this crate decodes, or is damaged.
    Decode(DecodeError),
    /// The picture could not be prepared for the model.
    Image(ImageError),
    /// The model failed.
    Model(ModelError),
}

impl fmt::Display for ChainError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ChainError::Read(e) => write!(f, "the file cannot be read: {e}"),
            ChainError::Decode(e) => e.fmt(f),
            ChainError::Image(e) => e.fmt(f),
            ChainError::Model(e) => write!(f, "the model failed: {e}"),
        }
    }
}

impl std::error::Error for ChainError {}

impl From<io::Error> for ChainError {
    fn from(e: io::Error) -> Self {
        ChainError::Read(e)
    }
}

impl From<DecodeError> for ChainError {
    fn from(e: DecodeError) -> Self {
        ChainError::Decode(e)
    }
}

impl From<ImageError> for ChainError {
    fn from(e: ImageError) -> Self {
        ChainError::Image(e)
    }
}

impl From<ModelError> for ChainError {
    fn from(e: ModelError) -> Self {
        ChainError::Model(e)
    }
}

/// The CLIP visual model, ViT-B-32 as Immich exports it: one picture of
/// 3 x 224 x 224 in, a 512-value embedding out.
#[derive(Debug)]
pub struct ClipImage {
    model: Model,
}

impl ClipImage {
    /// Values in one embedding.
    pub const DIMENSIONS: usize = 512;

    const INPUT: [usize; 4] = [1, 3, CLIP_IMAGE_SIZE, CLIP_IMAGE_SIZE];

    /// Load the visual model from `path`. ONNX Runtime must be loaded first
    /// ([`crate::runtime::load`]).
    ///
    /// # Errors
    ///
    /// The model does not load, or its input is not one 3 x 224 x 224
    /// picture.
    pub fn open(path: &Path, threads: Option<usize>) -> Result<ClipImage, ModelError> {
        let model = Model::open(path, threads)?;
        let fits = model.input_shape().len() == 4
            && model
                .input_shape()
                .iter()
                .zip(Self::INPUT)
                .all(|(&have, want)| have == -1 || have == want as i64);
        if !fits {
            return Err(ModelError::new(format!(
                "{}: the input is {:?}, not a 1 x 3 x 224 x 224 picture",
                path.display(),
                model.input_shape()
            )));
        }
        Ok(ClipImage { model })
    }

    /// The unit-length embedding of an RGB picture.
    ///
    /// # Errors
    ///
    /// The picture cannot be prepared, or the model fails or gives a
    /// different number of values.
    pub fn embed<'a>(&self, picture: impl Into<ImageView<'a>>) -> Result<Vec<f32>, ChainError> {
        let input = preprocess::clip_preprocess(picture, false)?;
        let output = self.model.run(&Self::INPUT, input)?;
        if output.len() != Self::DIMENSIONS {
            return Err(ChainError::Model(ModelError::new(format!(
                "the model gave {} values, not {}",
                output.len(),
                Self::DIMENSIONS
            ))));
        }
        Ok(unit(output))
    }

    /// The embedding of the picture in the file at `path`, read as the
    /// image-embedding task reads it: as stored, or turned upright when
    /// `upright` is set.
    ///
    /// # Errors
    ///
    /// See [`ChainError`].
    pub fn embed_file(&self, path: &Path, upright: bool) -> Result<Vec<f32>, ChainError> {
        let bytes = decode::read_file(path)?;
        let decoded = decode::decode(&bytes)?;
        drop(bytes);
        let picture = if upright {
            decoded.upright()
        } else {
            decoded.image
        };
        self.embed(&picture)
    }

    /// [`ClipImage::embed_file`] for each of `paths`, `workers` pictures at a
    /// time, in the order given.
    pub fn embed_files(
        &self,
        paths: &[PathBuf],
        workers: usize,
        upright: bool,
    ) -> Vec<Result<Vec<f32>, ChainError>> {
        parallel_map(paths.len(), workers, |i| {
            self.embed_file(&paths[i], upright)
        })
    }
}

/// `vector` scaled to unit length, as `clip_service._unit` scales it. The
/// length is summed in `f64`; the result is within a few `f32` steps of
/// numpy's, far inside the 1e-5 the reference vectors allow.
fn unit(vector: Vec<f32>) -> Vec<f32> {
    let norm = vector
        .iter()
        .map(|&v| f64::from(v) * f64::from(v))
        .sum::<f64>()
        .sqrt()
        .max(1e-12);
    vector
        .into_iter()
        .map(|v| (f64::from(v) / norm) as f32)
        .collect()
}

/// `work(i)` for every `i` below `n`, on `workers` threads (at least one, at
/// most `n`), in order of `i`.
fn parallel_map<T, F>(n: usize, workers: usize, work: F) -> Vec<T>
where
    T: Send,
    F: Fn(usize) -> T + Sync,
{
    let slots: Vec<Mutex<Option<T>>> = (0..n).map(|_| Mutex::new(None)).collect();
    let next = AtomicUsize::new(0);
    std::thread::scope(|scope| {
        for _ in 0..workers.clamp(1, n.max(1)) {
            scope.spawn(|| {
                loop {
                    let i = next.fetch_add(1, Ordering::Relaxed);
                    if i >= n {
                        break;
                    }
                    let result = work(i);
                    *slots[i].lock().unwrap_or_else(|e| e.into_inner()) = Some(result);
                }
            });
        }
    });
    slots
        .into_iter()
        .map(|slot| {
            slot.into_inner()
                .unwrap_or_else(|e| e.into_inner())
                .expect("every index below n is taken by one worker")
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parallel_map_keeps_the_order_for_any_number_of_workers() {
        for workers in [0, 1, 3, 64] {
            let squares = parallel_map(10, workers, |i| i * i);
            assert_eq!(squares, (0..10).map(|i| i * i).collect::<Vec<_>>());
        }
        assert!(parallel_map(0, 4, |i| i).is_empty());
    }

    #[test]
    fn unit_gives_length_one_and_keeps_a_zero_vector_finite() {
        let v = unit(vec![3.0, 4.0]);
        assert!((v[0] - 0.6).abs() < 1e-7 && (v[1] - 0.8).abs() < 1e-7);
        assert_eq!(unit(vec![0.0, 0.0]), vec![0.0, 0.0]);
    }
}
