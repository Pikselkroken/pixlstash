//! Processing chains: a picture's file in, a model's answer out.
//!
//! Each chain does in Rust what a backend task does in Python, step for step,
//! so its answers match the ones already stored:
//!
//! - [`ClipImage`]: the image-embedding task. The file is decoded as stored,
//!   not turned upright (the task opens it with `Image.open(...).convert("RGB")`),
//!   preprocessed as `clip_service.preprocess_image` does, run through the
//!   CLIP visual model and scaled to unit length.
//! - [`Wd14`]: the WD14 tagger. The file is decoded and turned upright, as
//!   `ImageLoadingDatasetPrepper` reads it, preprocessed as its
//!   `preprocess_image` does, run through the model, and the general tags at
//!   or above the threshold are named as `WD14Service` names them.
//!
//! Pictures are prepared on several threads at once, and take turns on the
//! model, whose runs ONNX Runtime spreads over its own threads.

use std::collections::HashSet;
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
    /// A bug in this crate: the code for this picture panicked. The message
    /// is the panic's.
    Panic(String),
}

impl fmt::Display for ChainError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ChainError::Read(e) => write!(f, "the file cannot be read: {e}"),
            ChainError::Decode(e) => e.fmt(f),
            ChainError::Image(e) => e.fmt(f),
            ChainError::Model(e) => write!(f, "the model failed: {e}"),
            ChainError::Panic(message) => {
                write!(f, "libpixlstash failed on this picture: {message}")
            }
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
        finite(&output)?;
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
            decoded.upright()?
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
            guarded(|| self.embed_file(&paths[i], upright))
        })
    }
}

/// A WD14 tagger (`SmilingWolf/wd-*-tagger-v3`): one BGR picture of
/// `size` x `size` in, as rows of pixels with values 0 to 255, and one
/// probability per tag in its `selected_tags.csv` out.
#[derive(Debug)]
pub struct Wd14 {
    model: Model,
    size: usize,
    /// The output index and name of each general tag, in the file's order.
    general: Vec<(usize, String)>,
}

impl Wd14 {
    /// The tag file's category for general tags. The others are ratings (9)
    /// and characters (4), which `WD14Service` does not store.
    const GENERAL: &'static str = "0";

    /// Load the model from `model` and its tag list from `tags`. ONNX
    /// Runtime must be loaded first ([`crate::runtime::load`]).
    ///
    /// # Errors
    ///
    /// The model does not load or does not take one square BGR picture; the
    /// tag file cannot be read, or its header is not `tag_id,name,category`.
    pub fn open(model: &Path, tags: &Path, threads: Option<usize>) -> Result<Wd14, ModelError> {
        let text =
            read_tag_file(tags).map_err(|e| ModelError::new(format!("{}: {e}", tags.display())))?;
        let general =
            general_tags(&text).map_err(|e| ModelError::new(format!("{}: {e}", tags.display())))?;
        let model_path = model;
        let model = Model::open(model_path, threads)?;
        let size = match model.input_shape() {
            [batch, height, width, 3] if (*batch == -1 || *batch == 1) && height == width => {
                usize::try_from(*height).ok().filter(|&s| s > 0)
            }
            _ => None,
        };
        let Some(size) = size else {
            return Err(ModelError::new(format!(
                "{}: the input is {:?}, not 1 x size x size x 3 BGR pictures",
                model_path.display(),
                model.input_shape()
            )));
        };
        Ok(Wd14 {
            model,
            size,
            general,
        })
    }

    /// The general tags' names as the tag file gives them, in the order of
    /// [`Wd14::probabilities`].
    pub fn general_tags(&self) -> impl ExactSizeIterator<Item = &str> {
        self.general.iter().map(|(_, name)| name.as_str())
    }

    /// The probability of each general tag for an RGB picture.
    ///
    /// # Errors
    ///
    /// The picture cannot be prepared, or the model fails or gives fewer
    /// values than the tag file has rows.
    pub fn probabilities<'a>(
        &self,
        picture: impl Into<ImageView<'a>>,
    ) -> Result<Vec<f32>, ChainError> {
        let input = preprocess::wd14_preprocess(picture, self.size)?;
        let output = self.model.run(&[1, self.size, self.size, 3], input)?;
        let needed = self.general.last().map_or(0, |&(at, _)| at + 1);
        if output.len() < needed {
            return Err(ChainError::Model(ModelError::new(format!(
                "the model gave {} values; the tag file needs {needed}",
                output.len()
            ))));
        }
        let probabilities: Vec<f32> = self.general.iter().map(|&(at, _)| output[at]).collect();
        finite(&probabilities)?;
        Ok(probabilities)
    }

    /// [`Wd14::probabilities`] for the file at `path`, decoded and turned
    /// upright as the tagging task reads it.
    ///
    /// # Errors
    ///
    /// See [`ChainError`].
    pub fn probabilities_file(&self, path: &Path) -> Result<Vec<f32>, ChainError> {
        let bytes = decode::read_file(path)?;
        let decoded = decode::decode(&bytes)?;
        drop(bytes);
        self.probabilities(&decoded.upright()?)
    }

    /// [`Wd14::probabilities_file`] for each of `paths`, `workers` pictures
    /// at a time, in the order given.
    pub fn probabilities_files(
        &self,
        paths: &[PathBuf],
        workers: usize,
    ) -> Vec<Result<Vec<f32>, ChainError>> {
        parallel_map(paths.len(), workers, |i| {
            guarded(|| self.probabilities_file(&paths[i]))
        })
    }

    /// The tags `WD14Service` stores for `probabilities`: each general tag
    /// at or above `threshold` and not in `exclude` (by its name in the tag
    /// file), most probable first, named as `sanitise_tag` names it.
    ///
    /// The threshold is compared in `f32`, as numpy compares a `float32`
    /// with a Python float. Equal probabilities keep the file's order, as
    /// Python's stable sort keeps it.
    pub fn tags(
        &self,
        probabilities: &[f32],
        threshold: f64,
        exclude: &HashSet<String>,
    ) -> Vec<String> {
        let threshold = threshold as f32;
        let mut picked: Vec<(&str, f32)> = self
            .general
            .iter()
            .zip(probabilities)
            .filter(|&((_, name), &p)| p >= threshold && !exclude.contains(name))
            .map(|((_, name), &p)| (name.as_str(), p))
            .collect();
        picked.sort_by(|a, b| b.1.total_cmp(&a.1));
        picked
            .into_iter()
            .map(|(name, _)| sanitise_tag(name))
            .filter(|tag| !tag.is_empty())
            .collect()
    }
}

/// An error when the model gave a value that is not finite, so that a NaN
/// row always means a picture that failed with an error to say why.
fn finite(values: &[f32]) -> Result<(), ChainError> {
    match values.iter().position(|v| !v.is_finite()) {
        Some(at) => Err(ChainError::Model(ModelError::new(format!(
            "the model gave {} at value {at}",
            values[at]
        )))),
        None => Ok(()),
    }
}

/// The largest tag file [`Wd14::open`] reads: 16 MiB. WD14's own is about
/// 300 KB; parsed, a file takes many times its size in memory.
const MAX_TAG_FILE_BYTES: u64 = 16 << 20;

fn read_tag_file(path: &Path) -> io::Result<String> {
    use std::io::Read;
    let mut text = String::new();
    std::fs::File::open(path)?
        .take(MAX_TAG_FILE_BYTES + 1)
        .read_to_string(&mut text)?;
    if text.len() as u64 > MAX_TAG_FILE_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::FileTooLarge,
            format!("the tag file is larger than {MAX_TAG_FILE_BYTES} bytes"),
        ));
    }
    Ok(text)
}

/// The output index and name of every general tag in a `selected_tags.csv`,
/// read as Python's `csv.reader` reads it.
fn general_tags(text: &str) -> Result<Vec<(usize, String)>, String> {
    let rows = parse_csv(text);
    let Some((header, rows)) = rows.split_first() else {
        return Err("the tag file is empty".into());
    };
    if header.len() < 3 || header[..3] != ["tag_id", "name", "category"] {
        return Err(format!("unexpected tag file header {header:?}"));
    }
    let mut general = Vec::new();
    for (at, row) in rows.iter().enumerate() {
        if row.len() < 3 {
            return Err(format!(
                "row {} has {} fields, not 3 or more",
                at + 2,
                row.len()
            ));
        }
        if row[2] == Wd14::GENERAL {
            general.push((at, row[1].clone()));
        }
    }
    Ok(general)
}

/// Rows of comma-separated fields, as Python's `csv.reader` gives them with
/// its default dialect: a field in double quotes may hold commas, line
/// breaks and doubled quotes; a quote inside an unquoted field is kept as it
/// is; a blank line is a row with no fields.
fn parse_csv(text: &str) -> Vec<Vec<String>> {
    let mut rows = Vec::new();
    let mut row: Vec<String> = Vec::new();
    let mut field = String::new();
    let mut quoted = false;
    let mut field_start = true;
    let mut line_started = false;
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if quoted {
            if c != '"' {
                field.push(c);
            } else if chars.peek() == Some(&'"') {
                chars.next();
                field.push('"');
            } else {
                quoted = false;
            }
            continue;
        }
        match c {
            '\r' | '\n' => {
                if c == '\r' && chars.peek() == Some(&'\n') {
                    chars.next();
                }
                if line_started {
                    row.push(std::mem::take(&mut field));
                }
                rows.push(std::mem::take(&mut row));
                field_start = true;
                line_started = false;
                continue;
            }
            '"' if field_start => quoted = true,
            ',' => row.push(std::mem::take(&mut field)),
            _ => field.push(c),
        }
        field_start = c == ',';
        line_started = true;
    }
    if line_started {
        row.push(field);
        rows.push(row);
    }
    rows
}

/// `caption_utils.sanitise_tag`: `tag.replace("_", " ").strip().lower()`.
/// Python's `strip` also takes the separators U+001C to U+001F, which Rust's
/// `trim` keeps.
fn sanitise_tag(tag: &str) -> String {
    tag.replace('_', " ")
        .trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
        .to_lowercase()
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

/// Run one picture's work, turning a panic into [`ChainError::Panic`], so a
/// bug met on one picture fails that picture and not the whole batch.
///
/// Rust's panic hook still prints the panic to stderr. Nothing the closure
/// holds outlives it except a model's session, whose lock recovers from
/// poisoning: ONNX Runtime does not run Rust code, so a panic cannot leave it
/// half way through a call.
pub(crate) fn guarded<T>(work: impl FnOnce() -> Result<T, ChainError>) -> Result<T, ChainError> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work))
        .unwrap_or_else(|payload| Err(ChainError::Panic(panic_message(payload.as_ref()))))
}

/// The message a panic was raised with.
pub(crate) fn panic_message(payload: &(dyn std::any::Any + Send)) -> String {
    payload
        .downcast_ref::<&str>()
        .map(|s| (*s).to_string())
        .or_else(|| payload.downcast_ref::<String>().cloned())
        .unwrap_or_else(|| "a panic with no message".to_string())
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
    fn a_panic_on_one_picture_fails_that_picture_only() {
        let results = parallel_map(3, 2, |i| {
            guarded(|| {
                assert_ne!(i, 1, "picture {i} met a bug");
                Ok(i)
            })
        });
        assert!(matches!(results[0], Ok(0)));
        assert!(
            matches!(&results[1], Err(ChainError::Panic(m)) if m.contains("picture 1 met a bug"))
        );
        assert!(matches!(results[2], Ok(2)));
    }

    #[test]
    fn parallel_map_keeps_the_order_for_any_number_of_workers() {
        for workers in [0, 1, 3, 64] {
            let squares = parallel_map(10, workers, |i| i * i);
            assert_eq!(squares, (0..10).map(|i| i * i).collect::<Vec<_>>());
        }
        assert!(parallel_map(0, 4, |i| i).is_empty());
    }

    #[test]
    fn csv_reads_as_pythons_csv_reader() {
        let rows = parse_csv("a,b\r\n\n\"x,\"\"y\"\"\",z\"q\n,\n\"\"\nlast");
        let want: Vec<Vec<&str>> = vec![
            vec!["a", "b"],
            vec![],
            vec!["x,\"y\"", "z\"q"],
            vec!["", ""],
            vec![""],
            vec!["last"],
        ];
        assert_eq!(rows, want);
    }

    #[test]
    fn general_tags_keep_their_output_index() {
        let text = "tag_id,name,category,count\n1,general,9,5\n2,1girl,0,4\n3,someone,4,1\n4,\"don't_say_\"\"lazy\"\"\",0,1\n";
        let tags = general_tags(text).unwrap();
        assert_eq!(
            tags,
            vec![
                (1, "1girl".to_string()),
                (3, "don't_say_\"lazy\"".to_string())
            ]
        );
        assert!(general_tags("id,name,category\n").is_err());
        assert!(general_tags("tag_id,name,category\n1,a\n").is_err());
    }

    #[test]
    fn sanitise_tag_is_pythons() {
        assert_eq!(sanitise_tag("Open_Mouth"), "open mouth");
        assert_eq!(sanitise_tag("_x_"), "x");
        assert_eq!(sanitise_tag("\u{1c}^_^\u{1f}"), "^ ^");
        assert_eq!(sanitise_tag("_"), "");
    }

    #[test]
    fn unit_gives_length_one_and_keeps_a_zero_vector_finite() {
        let v = unit(vec![3.0, 4.0]);
        assert!((v[0] - 0.6).abs() < 1e-7 && (v[1] - 0.8).abs() < 1e-7);
        assert_eq!(unit(vec![0.0, 0.0]), vec![0.0, 0.0]);
    }
}
