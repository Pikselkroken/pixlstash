//! The Python module: numpy arrays in, numpy arrays out.
//!
//! An image is a `uint8` array of shape `(height, width)` for grey,
//! `(height, width, 3)` for RGB or `(height, width, 4)` for RGBA, in any
//! memory layout. Each function
//! releases the GIL while it works, so loader threads run in parallel.
//!
//! Every picture is copied while the GIL is held, before any work starts.
//! Reading numpy's memory in place with the GIL released is not safe, even
//! for a read-only array over a `bytes` object: numpy can make a writeable
//! array over the same `bytes` (an unpickled array is one), and
//! `ndarray.__setstate__` can free the `bytes` from another thread. Both
//! were shown in review, the second as a crash.
//!
//! The `_batch` functions prepare many pictures at once, one picture per
//! thread at a time. That is where the threads go: one picture's work is
//! small and already uses vector instructions, and pictures are independent,
//! so running several side by side scales with the cores and needs no
//! coordination inside a picture.

use std::collections::HashSet;
use std::num::NonZeroUsize;
use std::path::PathBuf;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use numpy::{PyArray1, PyArrayDyn, PyArrayMethods, PyReadonlyArrayDyn, PyUntypedArrayMethods};
use pyo3::create_exception;
use pyo3::exceptions::{PyMemoryError, PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::batch::panic_message;
use crate::chain::{ChainError, ClipImage, Wd14, guarded};
use crate::decode::DecodeError;
use crate::image::{Image, ImageError, ImageView, check_size};
use crate::prepare::{self, ClipPrepared, PrepareError};
use crate::runtime::{self, ModelError};
use crate::{opencv, orient, pillow, preprocess};

fn value_error(err: ImageError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

/// Copy a numpy array's pixels into `buffer`, reusing its memory, and say
/// whether the array had a channel axis, so the result can be given back in
/// the same shape.
///
/// A C-ordered array is copied in one go. Any other is read in logical order,
/// so a reversed, sliced or Fortran-ordered view works too. (`as_slice`
/// alone would also take a Fortran-ordered array, whose memory is not in row
/// order.)
///
/// A reused buffer matters for large pictures: much of the cost of copying
/// into a fresh 36 MB buffer is the kernel handing out its pages, and the
/// copy is made while the GIL is held, so other threads wait for it.
fn copy_pixels(array: &PyReadonlyArrayDyn<'_, u8>, mut buffer: Vec<u8>) -> PyResult<(Image, bool)> {
    let shape = array.shape().to_vec();
    let (height, width, channels, has_axis) = match shape.as_slice() {
        [h, w] => (*h, *w, 1, false),
        [h, w, c] => (*h, *w, *c, true),
        _ => {
            return Err(PyValueError::new_err(format!(
                "an image is (height, width) or (height, width, channels); got shape {shape:?}"
            )));
        }
    };
    buffer.clear();
    if array.is_c_contiguous()
        && let Ok(slice) = array.as_slice()
    {
        buffer.extend_from_slice(slice);
    } else {
        buffer.extend(array.as_array().iter().copied());
    }
    let image = Image::new(width, height, channels, buffer).map_err(value_error)?;
    Ok((image, has_axis))
}

/// [`copy_pixels`] into a new buffer, for a `uint8` array given as `object`.
///
/// rust-numpy's read borrow of the array is released here, before the caller
/// releases the GIL. Held across that, it panicked when it was released: if
/// another thread had swapped the array's memory meanwhile (with
/// `__setstate__`), rust-numpy no longer found its record of the borrow, and
/// a panic while releasing it aborts the process.
fn to_image(object: &Bound<'_, PyAny>) -> PyResult<(Image, bool)> {
    let array = object.extract::<PyReadonlyArrayDyn<'_, u8>>()?;
    copy_pixels(&array, Vec::new())
}

/// Give an [`Image`] back as a numpy array.
fn to_array<'py>(
    py: Python<'py>,
    image: Image,
    with_axis: bool,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (w, h, c) = (image.width(), image.height(), image.channels());
    let flat = PyArray1::from_vec(py, image.into_data());
    let shape: Vec<usize> = if with_axis || c != 1 {
        vec![h, w, c]
    } else {
        vec![h, w]
    };
    flat.reshape(shape)
}

/// Give a float vector back as a numpy array of the given shape.
fn to_float_array<'py>(
    py: Python<'py>,
    values: Vec<f32>,
    shape: Vec<usize>,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    PyArray1::from_vec(py, values).reshape(shape)
}

/// Resize as Pillow's ``Image.resize((width, height), filter)`` does for an
/// ``L``, ``RGB`` or ``RGBA`` image (a 4-channel array is RGBA).
///
/// ``filter`` is ``"nearest"``, ``"box"``, ``"bilinear"``, ``"hamming"``,
/// ``"bicubic"`` or ``"lanczos"``.
#[pyfunction]
#[pyo3(signature = (image, width, height, filter = "bicubic"))]
fn resize_pillow<'py>(
    py: Python<'py>,
    image: Bound<'py, PyAny>,
    width: usize,
    height: usize,
    filter: &str,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    no_panic(|| {
        let nearest = filter.eq_ignore_ascii_case("nearest");
        let filter = if nearest {
            None
        } else {
            Some(
                pillow::Filter::from_name(filter)
                    .ok_or_else(|| PyValueError::new_err(format!("unknown filter {filter:?}")))?,
            )
        };
        let (img, axis) = to_image(&image)?;
        let out = py
            .detach(|| match filter {
                Some(filter) => pillow::resize(img.view(), width, height, filter),
                None => pillow::resize_nearest(img.view(), width, height),
            })
            .map_err(value_error)?;
        to_array(py, out, axis)
    })
}

/// Resize as ``cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)``.
#[pyfunction]
fn resize_area<'py>(
    py: Python<'py>,
    image: Bound<'py, PyAny>,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    no_panic(|| {
        let (img, axis) = to_image(&image)?;
        let out = py
            .detach(|| opencv::resize_area(img.view(), width, height))
            .map_err(value_error)?;
        to_array(py, out, axis)
    })
}

create_exception!(
    libpixlstash,
    InternalError,
    PyRuntimeError,
    "A bug in libpixlstash, met on this input. A ``RuntimeError``, so \
     ``except Exception`` catches it; its own class, so a caller can tell it \
     from a model's failure."
);

/// An [`InternalError`] for a panic in this crate. PyO3 would raise
/// `PanicException`, which derives from `BaseException`, so a caller's
/// `except Exception` would not catch it.
fn panic_error(message: &str) -> PyErr {
    InternalError::new_err(format!("libpixlstash failed: {message}"))
}

/// Run `work`, turning a panic into [`panic_error`]. Every function and
/// method of the module runs its body in this.
fn no_panic<T>(work: impl FnOnce() -> PyResult<T>) -> PyResult<T> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work))
        .unwrap_or_else(|payload| Err(panic_error(&panic_message(payload.as_ref()))))
}

/// The ``OSError`` for a file that could not be read, with the system's
/// error number: ``errno`` everywhere, and ``winerror`` on Windows. The
/// backend decides from these whether a read is tried again later. PyO3's
/// own conversion picks the right subclass but sets neither.
fn os_error(err: std::io::Error) -> PyErr {
    let message = err.to_string();
    match err.raw_os_error() {
        // OSError(errno, strerror, filename, winerror) takes errno from the
        // Windows code, and picks the subclass from errno.
        #[cfg(windows)]
        Some(code) => PyOSError::new_err((0, message, Option::<String>::None, code)),
        #[cfg(not(windows))]
        Some(code) => PyOSError::new_err((code, message)),
        None => PyErr::from(err),
    }
}

fn decode_error(err: DecodeError) -> PyErr {
    match err {
        DecodeError::OutOfMemory(_) => PyMemoryError::new_err(err.to_string()),
        other => PyValueError::new_err(other.to_string()),
    }
}

/// Decode a JPEG, PNG or WebP file's bytes to the RGB pixels
/// ``Image.open(...).convert("RGB")`` gives, as a ``uint8`` array of shape
/// ``(height, width, 3)``, and the EXIF orientation (1 to 8) the backend
/// would turn it by.
///
/// With ``upright=True`` the pixels are turned upright already, as
/// ``exif_transposed(Image.open(...)).convert("RGB")`` gives them, and the
/// orientation says what was done.
///
/// A ``bytes`` object cannot change or be freed while this holds it, so it
/// is read where it is, with the GIL released.
#[pyfunction]
#[pyo3(signature = (data, upright = false))]
fn decode<'py>(
    py: Python<'py>,
    data: Bound<'py, PyBytes>,
    upright: bool,
) -> PyResult<(Bound<'py, PyArrayDyn<u8>>, u16)> {
    no_panic(|| {
        let bytes = data.as_bytes();
        let (image, orientation) =
            py.detach(|| decode_one(bytes, upright).map_err(decode_error))?;
        // rust-numpy panics when numpy cannot be imported, for one, which a
        // process short of memory meets here.
        Ok((to_array(py, image, true)?, orientation))
    })
}

/// [`decode`] for a file, read without the GIL.
///
/// Only a regular file of at most 1 GiB is read; anything else is an
/// ``OSError``.
#[pyfunction]
#[pyo3(signature = (path, upright = false))]
fn read<'py>(
    py: Python<'py>,
    path: PathBuf,
    upright: bool,
) -> PyResult<(Bound<'py, PyArrayDyn<u8>>, u16)> {
    no_panic(|| {
        let (image, orientation) = py.detach(|| -> PyResult<(Image, u16)> {
            let bytes = crate::decode::read_file(&path).map_err(os_error)?;
            decode_one(&bytes, upright).map_err(decode_error)
        })?;
        // rust-numpy panics when numpy cannot be imported, for one, which a
        // process short of memory meets here.
        Ok((to_array(py, image, true)?, orientation))
    })
}

/// Whether the file is a GIF with more than one frame, as Pillow's
/// ``Image.open(path).is_animated`` says, read without the GIL and without
/// decoding pixels.
///
/// Only a regular file of at most 1 GiB is read; anything else is an
/// ``OSError``. A file that is not a GIF, or that Pillow could not open or
/// check, is a ``ValueError``.
#[pyfunction]
fn gif_is_animated(py: Python<'_>, path: PathBuf) -> PyResult<bool> {
    no_panic(|| {
        py.detach(|| -> PyResult<bool> {
            let bytes = crate::decode::read_file(&path).map_err(os_error)?;
            crate::gif::is_animated(&bytes).map_err(decode_error)
        })
    })
}

fn decode_one(bytes: &[u8], upright: bool) -> Result<(Image, u16), DecodeError> {
    let decoded = crate::decode::decode(bytes)?;
    let orientation = decoded.orientation;
    let image = if upright {
        decoded.upright()?
    } else {
        decoded.image
    };
    Ok((image, orientation))
}

/// Turn the image upright for an EXIF orientation of 1 to 8, as
/// ``ImageOps.exif_transpose`` does.
#[pyfunction]
fn exif_transpose<'py>(
    py: Python<'py>,
    image: Bound<'py, PyAny>,
    orientation: u16,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    no_panic(|| {
        let (img, axis) = to_image(&image)?;
        let out = py
            .detach(|| orient::exif_transpose(img.view(), orientation))
            .map_err(value_error)?;
        to_array(py, out, axis)
    })
}

/// CLIP's preprocessing: a ``float32`` array of shape ``(3, 224, 224)``.
///
/// ``image`` is the picture's grey, RGB or RGBA pixels. For a ``P`` or ``1``
/// picture, pass ``picture.convert("RGB")`` and ``nearest=True``: Pillow
/// resizes those with nearest neighbour.
#[pyfunction]
#[pyo3(signature = (image, nearest = false))]
fn clip_preprocess<'py>(
    py: Python<'py>,
    image: Bound<'py, PyAny>,
    nearest: bool,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    no_panic(|| {
        let (img, _) = to_image(&image)?;
        let out = py
            .detach(|| preprocess::clip_preprocess(img.view(), nearest))
            .map_err(value_error)?;
        let side = preprocess::CLIP_IMAGE_SIZE;
        to_float_array(py, out, vec![3, side, side])
    })
}

/// WD14's preprocessing of an RGB image: a ``float32`` BGR array of shape
/// ``(size, size, 3)``.
#[pyfunction]
#[pyo3(signature = (image, size = preprocess::WD14_IMAGE_SIZE))]
fn wd14_preprocess<'py>(
    py: Python<'py>,
    image: Bound<'py, PyAny>,
    size: usize,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    no_panic(|| {
        let (img, _) = to_image(&image)?;
        let out = py
            .detach(|| preprocess::wd14_preprocess(img.view(), size))
            .map_err(value_error)?;
        to_float_array(py, out, vec![size, size, 3])
    })
}

/// The thread count for a batch of `n` pictures: `threads` if given, else
/// one per core. Never more than there are cores or pictures: more threads
/// would not run any faster, and each holds a copy of a picture.
fn batch_threads(threads: Option<usize>, n: usize) -> PyResult<usize> {
    let cores = std::thread::available_parallelism().map_or(1, NonZeroUsize::get);
    let wanted = match threads {
        Some(0) => return Err(PyValueError::new_err("threads must be at least 1")),
        Some(t) => t.min(cores),
        None => cores,
    };
    Ok(wanted.min(n).max(1))
}

/// Prepare each of `images` with `work`, `threads` pictures at a time, into
/// one buffer of `per` values per picture.
///
/// Each thread takes the next picture, holds the GIL only to copy it in,
/// and prepares it without the GIL. So the pictures are never all copied up
/// front: one per thread is, into a buffer the thread reuses.
///
/// If a picture fails, the batch stops. The `ValueError` names the lowest
/// failing picture among those started, with the original error as its
/// cause; with several threads, which pictures started can vary.
fn run_batch<F>(
    py: Python<'_>,
    images: &[Py<PyAny>],
    per: usize,
    threads: Option<usize>,
    work: F,
) -> PyResult<Vec<f32>>
where
    F: Fn(usize, ImageView<'_>) -> Result<Vec<f32>, ImageError> + Sync,
{
    let n = images.len();
    let threads = batch_threads(threads, n)?;
    let total = n
        .checked_mul(per)
        .ok_or_else(|| PyMemoryError::new_err("the batch's output is too large"))?;
    let mut out = Vec::new();
    // A failed allocation would abort the process, so ask first.
    out.try_reserve_exact(total).map_err(|err| {
        PyMemoryError::new_err(format!(
            "cannot allocate {n} pictures of {per} values: {err}"
        ))
    })?;
    out.resize(total, 0f32);
    if n == 0 {
        return Ok(out);
    }

    let next = AtomicUsize::new(0);
    let failure: Mutex<Option<(usize, PyErr)>> = Mutex::new(None);
    {
        let slots: Vec<Mutex<&mut [f32]>> = out.chunks_mut(per).map(Mutex::new).collect();
        py.detach(|| {
            std::thread::scope(|scope| {
                for _ in 0..threads {
                    scope.spawn(|| {
                        let mut spare = Vec::new();
                        loop {
                            let i = next.fetch_add(1, Ordering::Relaxed);
                            if i >= n {
                                break;
                            }
                            if failure.lock().unwrap_or_else(|e| e.into_inner()).is_some() {
                                break;
                            }
                            let copied = Python::attach(|py| {
                                let array =
                                    images[i].bind(py).extract::<PyReadonlyArrayDyn<'_, u8>>()?;
                                copy_pixels(&array, std::mem::take(&mut spare))
                            });
                            let prepared = copied
                                .and_then(|(img, _)| {
                                    // A bug met on this picture names it, with
                                    // the panic's own message.
                                    let result = match std::panic::catch_unwind(
                                        std::panic::AssertUnwindSafe(|| work(i, img.view())),
                                    ) {
                                        Ok(prepared) => prepared.map_err(value_error),
                                        Err(payload) => {
                                            Err(panic_error(&panic_message(payload.as_ref())))
                                        }
                                    };
                                    spare = img.into_data();
                                    result
                                })
                                .and_then(|values| {
                                    // Checked so a wrong length is an error, not a
                                    // panic in `copy_from_slice`.
                                    if values.len() == per {
                                        Ok(values)
                                    } else {
                                        Err(PyValueError::new_err(format!(
                                            "prepared {} values, expected {per}",
                                            values.len()
                                        )))
                                    }
                                });
                            match prepared {
                                Ok(values) => slots[i]
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .copy_from_slice(&values),
                                Err(err) => {
                                    let mut slot =
                                        failure.lock().unwrap_or_else(|e| e.into_inner());
                                    if slot.as_ref().is_none_or(|(j, _)| i < *j) {
                                        *slot = Some((i, err));
                                    }
                                }
                            }
                        }
                    });
                }
            });
        });
    }
    match failure.into_inner().unwrap_or_else(|e| e.into_inner()) {
        Some((i, err)) => {
            // Keep the original error, a TypeError for a wrong dtype say, as
            // the cause. A bug stays an InternalError.
            let named = if err.is_instance_of::<InternalError>(py) {
                InternalError::new_err(format!("picture {i}: {err}"))
            } else {
                PyValueError::new_err(format!("picture {i}: {err}"))
            };
            named.set_cause(py, Some(err));
            Err(named)
        }
        None => Ok(out),
    }
}

/// [`clip_preprocess`] for many pictures: a ``float32`` array of shape
/// ``(len(images), 3, 224, 224)``.
///
/// ``nearest``, if given, holds one flag per picture, as ``nearest`` in
/// ``clip_preprocess``. ``threads`` defaults to one per core.
#[pyfunction]
#[pyo3(signature = (images, nearest = None, threads = None))]
fn clip_preprocess_batch<'py>(
    py: Python<'py>,
    images: Vec<Py<PyAny>>,
    nearest: Option<Vec<bool>>,
    threads: Option<usize>,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    no_panic(|| {
        let nearest = nearest.unwrap_or_else(|| vec![false; images.len()]);
        if nearest.len() != images.len() {
            return Err(PyValueError::new_err(format!(
                "{} pictures but {} nearest flags",
                images.len(),
                nearest.len()
            )));
        }
        let side = preprocess::CLIP_IMAGE_SIZE;
        let out = run_batch(py, &images, 3 * side * side, threads, |i, img| {
            preprocess::clip_preprocess(img, nearest[i])
        })?;
        to_float_array(py, out, vec![images.len(), 3, side, side])
    })
}

/// [`wd14_preprocess`] for many RGB pictures: a ``float32`` array of shape
/// ``(len(images), size, size, 3)``. ``threads`` defaults to one per core.
#[pyfunction]
#[pyo3(signature = (images, size = preprocess::WD14_IMAGE_SIZE, threads = None))]
fn wd14_preprocess_batch<'py>(
    py: Python<'py>,
    images: Vec<Py<PyAny>>,
    size: usize,
    threads: Option<usize>,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    no_panic(|| {
        check_size(size, size).map_err(value_error)?;
        let out = run_batch(py, &images, size * size * 3, threads, |_, img| {
            preprocess::wd14_preprocess(img, size)
        })?;
        to_float_array(py, out, vec![images.len(), size, size, 3])
    })
}

create_exception!(
    libpixlstash,
    Cancelled,
    pyo3::exceptions::PyException,
    "A picture a cancelled batch did not start."
);

/// A flag a batch checks between pictures. Set it from any thread to stop
/// the batch: pictures under way finish, and the rest fail with
/// ``Cancelled``.
#[pyclass(frozen)]
struct Cancel {
    set: AtomicBool,
}

#[pymethods]
impl Cancel {
    #[new]
    fn new() -> Self {
        Cancel {
            set: AtomicBool::new(false),
        }
    }

    /// Stop the batches that hold this flag.
    fn set(&self) {
        self.set.store(true, Ordering::Relaxed);
    }

    /// Clear the flag, for a batch that is started again.
    fn clear(&self) {
        self.set.store(false, Ordering::Relaxed);
    }

    /// Whether the flag is set.
    fn is_set(&self) -> bool {
        self.set.load(Ordering::Relaxed)
    }
}

/// The Python exception for one picture's [`PrepareError`], as
/// [`chain_error`] gives them, and ``Cancelled`` for a picture a cancelled
/// batch did not start.
fn prepare_error(py: Python<'_>, err: PrepareError) -> Py<PyAny> {
    let err = match err {
        PrepareError::Read(e) => os_error(e),
        PrepareError::Decode(e) => decode_error(e),
        PrepareError::Image(e) => value_error(e),
        PrepareError::Cancelled => Cancelled::new_err("the batch was cancelled"),
        PrepareError::Panic(message) => panic_error(&message),
    };
    err.into_value(py).into_any()
}

/// The prepared pictures as ``(inputs, hashes, errors)``: CLIP's inputs as a
/// ``float32`` array of shape ``(n, 3, 224, 224)``, the dHashes as a list of
/// 16 hex digits, and a dict from the place of each picture that failed to
/// its exception. A failed picture's input is NaN and its hash ``None``.
type Prepared<'py> = (
    Bound<'py, PyArrayDyn<f32>>,
    Vec<Option<String>>,
    Bound<'py, PyDict>,
);

fn prepared<'py>(
    py: Python<'py>,
    results: Vec<Result<ClipPrepared, PrepareError>>,
) -> PyResult<Prepared<'py>> {
    let n = results.len();
    let side = preprocess::CLIP_IMAGE_SIZE;
    let per = 3 * side * side;
    let mut inputs = Vec::new();
    inputs
        .try_reserve_exact(n * per)
        .map_err(|e| PyMemoryError::new_err(format!("{n} CLIP inputs: {e}")))?;
    let mut hashes = Vec::with_capacity(n);
    let errors = PyDict::new(py);
    for (i, result) in results.into_iter().enumerate() {
        match result {
            Ok(ClipPrepared { input, dhash }) => {
                inputs.extend(input);
                hashes.push(Some(dhash));
            }
            Err(err) => {
                inputs.extend(std::iter::repeat_n(f32::NAN, per));
                hashes.push(None);
                errors.set_item(i, prepare_error(py, err))?;
            }
        }
    }
    Ok((
        to_float_array(py, inputs, vec![n, 3, side, side])?,
        hashes,
        errors,
    ))
}

/// What the image embedding task makes from each picture file, from one
/// decode, turned upright by its EXIF orientation: CLIP's input and the dHash.
///
/// Returns ``(inputs, hashes, errors)``: a ``float32`` array of shape
/// ``(len(paths), 3, 224, 224)``, a list of 16-digit hex hashes, and a dict
/// from the place of each picture that failed to its exception: an
/// ``OSError`` for a file that cannot be read, a ``MemoryError`` for a
/// picture there is no memory for, a ``ValueError`` for one that does not
/// decode, ``Cancelled`` for one a cancelled batch did not start, and an
/// ``InternalError`` for a bug met on it. A failed picture's input is NaN
/// and its hash ``None``; the others are still made.
///
/// ``workers`` pictures are prepared at a time, without the GIL; by default
/// one per core. Setting ``cancel`` stops the batch between pictures.
#[pyfunction]
#[pyo3(signature = (paths, workers = None, cancel = None))]
fn clip_prepare_files<'py>(
    py: Python<'py>,
    paths: Vec<PathBuf>,
    workers: Option<usize>,
    cancel: Option<Py<Cancel>>,
) -> PyResult<Prepared<'py>> {
    no_panic(|| {
        let workers = batch_threads(workers, paths.len())?;
        let never = AtomicBool::new(false);
        let results = py.detach(|| {
            let flag = cancel.as_ref().map_or(&never, |c| &c.get().set);
            prepare::clip_prepare_files(&paths, workers, flag)
        });
        prepared(py, results)
    })
}

/// [`clip_prepare_files`] for frames already decoded, such as a video's,
/// given as RGB ``uint8`` arrays of shape ``(height, width, 3)``.
///
/// Returns ``(inputs, hashes, errors)`` as ``clip_prepare_files`` does. The
/// frames are copied in while the GIL is held, then prepared without it,
/// ``threads`` at a time.
#[pyfunction]
#[pyo3(signature = (frames, threads = None))]
fn clip_prepare_frames<'py>(
    py: Python<'py>,
    frames: Vec<Bound<'py, PyAny>>,
    threads: Option<usize>,
) -> PyResult<Prepared<'py>> {
    no_panic(|| {
        let threads = batch_threads(threads, frames.len())?;
        let images = frames
            .iter()
            .map(|frame| to_image(frame).map(|(image, _)| image))
            .collect::<PyResult<Vec<Image>>>()?;
        let results = py.detach(|| {
            crate::batch::parallel_map(images.len(), threads, |i| {
                prepare::guarded(|| prepare::clip_prepare(&images[i]))
            })
        });
        prepared(py, results)
    })
}

/// The dHash of an RGB ``uint8`` array of shape ``(height, width, 3)``, as
/// the image embedding task makes it: 16 hex digits.
#[pyfunction]
fn dhash(py: Python<'_>, image: Bound<'_, PyAny>) -> PyResult<String> {
    no_panic(|| {
        let (img, _) = to_image(&image)?;
        py.detach(|| prepare::dhash(&img))
            .map_err(|err| PyErr::from_value(prepare_error(py, err).into_bound(py)))
    })
}

fn model_error(err: ModelError) -> PyErr {
    PyRuntimeError::new_err(err.to_string())
}

/// The Python exception for one picture's [`ChainError`]: an `OSError` (with
/// its errno) for a file that cannot be read, so a caller can tell a missing
/// drive from a damaged picture; a `ValueError` for a picture that does not
/// decode or cannot be prepared; a `MemoryError` for a picture there is no
/// memory for; a `RuntimeError` for a failed model; an [`InternalError`], a
/// `RuntimeError` too, for a bug in this crate met on that picture.
fn chain_error(py: Python<'_>, err: ChainError) -> Py<PyAny> {
    let err = match err {
        ChainError::Read(e) => os_error(e),
        ChainError::Model(e) => model_error(e),
        ChainError::Panic(message) => panic_error(&message),
        ChainError::Decode(e) => decode_error(e),
        other => PyValueError::new_err(other.to_string()),
    };
    err.into_value(py).into_any()
}

/// Load ONNX Runtime from its shared library, given as an absolute path
/// (``libonnxruntime.so.1.x``, ``libonnxruntime.1.x.dylib`` or
/// ``onnxruntime.dll``). Once per process; loading the same library again
/// does nothing. The ``onnxruntime`` Python package's copy works:
/// ``onnxruntime/capi/`` holds it.
#[pyfunction]
fn load_onnxruntime(py: Python<'_>, library: PathBuf) -> PyResult<()> {
    no_panic(|| py.detach(|| runtime::load(&library)).map_err(model_error))
}

/// CLIP's visual model, from a picture's file to its unit-length embedding,
/// as the image-embedding task makes it. Call ``load_onnxruntime`` first.
///
/// ``path`` is the visual half of Immich's ViT-B-32 export
/// (``visual/model.onnx``). ``threads`` is ONNX Runtime's thread count for
/// one run; by default it uses every core.
#[pyclass(frozen)]
struct ClipImageModel {
    inner: ClipImage,
}

#[pymethods]
impl ClipImageModel {
    #[new]
    #[pyo3(signature = (path, threads = None))]
    fn new(py: Python<'_>, path: PathBuf, threads: Option<usize>) -> PyResult<Self> {
        no_panic(|| {
            if threads == Some(0) {
                return Err(PyValueError::new_err("threads must be at least 1"));
            }
            let inner = py
                .detach(|| ClipImage::open(&path, threads))
                .map_err(model_error)?;
            Ok(ClipImageModel { inner })
        })
    }

    /// The embeddings of the pictures in ``paths``, read as stored (or
    /// turned upright with ``upright=True``), ``workers`` pictures at a time.
    ///
    /// Returns ``(vectors, errors)``: a ``float32`` array of shape
    /// ``(len(paths), 512)``, and a dict from the place of each picture that
    /// failed to its exception. A failed picture's row is NaN; the others are
    /// still made.
    #[pyo3(signature = (paths, workers = None, upright = false))]
    fn embed_files<'py>(
        &self,
        py: Python<'py>,
        paths: Vec<PathBuf>,
        workers: Option<usize>,
        upright: bool,
    ) -> PyResult<(Bound<'py, PyArrayDyn<f32>>, Bound<'py, PyDict>)> {
        no_panic(|| {
            let n = paths.len();
            let workers = batch_threads(workers, n)?;
            let results = py.detach(|| self.inner.embed_files(&paths, workers, upright));
            let dims = ClipImage::DIMENSIONS;
            let mut vectors = Vec::with_capacity(n * dims);
            let errors = PyDict::new(py);
            for (i, result) in results.into_iter().enumerate() {
                match result {
                    Ok(vector) => vectors.extend(vector),
                    Err(err) => {
                        vectors.extend(std::iter::repeat_n(f32::NAN, dims));
                        errors.set_item(i, chain_error(py, err))?;
                    }
                }
            }
            Ok((to_float_array(py, vectors, vec![n, dims])?, errors))
        })
    }
}

/// One picture's tags, or `None` when it failed.
type PictureTags = Option<Vec<String>>;

/// WD14's model and tag list
/// (``SmilingWolf/wd-*-tagger-v3``), from a picture's file to its
/// tags, as the tagging task makes them. Call ``load_onnxruntime`` first.
///
/// ``model`` is its ``model.onnx`` and ``tags`` its ``selected_tags.csv``.
/// ``threads`` is ONNX Runtime's thread count for one run; by default it
/// uses every core.
#[pyclass(frozen)]
struct Wd14Model {
    inner: Wd14,
}

#[pymethods]
impl Wd14Model {
    #[new]
    #[pyo3(signature = (model, tags, threads = None))]
    fn new(
        py: Python<'_>,
        model: PathBuf,
        tags: PathBuf,
        threads: Option<usize>,
    ) -> PyResult<Self> {
        no_panic(|| {
            if threads == Some(0) {
                return Err(PyValueError::new_err("threads must be at least 1"));
            }
            let inner = py
                .detach(|| Wd14::open(&model, &tags, threads))
                .map_err(model_error)?;
            Ok(Wd14Model { inner })
        })
    }

    /// The general tags' names as the tag file gives them, in the order of
    /// ``probabilities``' columns.
    #[getter]
    fn general_tags(&self) -> PyResult<Vec<String>> {
        no_panic(|| Ok(self.inner.general_tags().map(str::to_owned).collect()))
    }

    /// The probability of each general tag for the pictures in ``paths``,
    /// turned upright as the tagging task reads them, ``workers`` pictures at
    /// a time.
    ///
    /// Returns ``(probabilities, errors)``: a ``float32`` array of shape
    /// ``(len(paths), len(general_tags))``, and a dict from the place of each
    /// picture that failed to its exception. A failed picture's row is NaN.
    #[pyo3(signature = (paths, workers = None))]
    fn probabilities<'py>(
        &self,
        py: Python<'py>,
        paths: Vec<PathBuf>,
        workers: Option<usize>,
    ) -> PyResult<(Bound<'py, PyArrayDyn<f32>>, Bound<'py, PyDict>)> {
        no_panic(|| {
            let n = paths.len();
            let workers = batch_threads(workers, n)?;
            let results = py.detach(|| self.inner.probabilities_files(&paths, workers));
            let tags = self.inner.general_tags().len();
            let mut values = Vec::new();
            values
                .try_reserve_exact(n * tags)
                .map_err(|e| PyMemoryError::new_err(format!("{n} pictures of {tags} tags: {e}")))?;
            let errors = PyDict::new(py);
            for (i, result) in results.into_iter().enumerate() {
                match result {
                    Ok(row) => values.extend(row),
                    Err(err) => {
                        values.extend(std::iter::repeat_n(f32::NAN, tags));
                        errors.set_item(i, chain_error(py, err))?;
                    }
                }
            }
            Ok((to_float_array(py, values, vec![n, tags])?, errors))
        })
    }

    /// The tags of the pictures in ``paths``, as the tagging task stores
    /// them: each general tag at or above ``threshold`` and not named in
    /// ``exclude`` (by its name in the tag file), most probable first, with
    /// underscores turned to spaces and in lower case.
    ///
    /// Returns ``(tags, errors)``: one list of tags per picture, ``None`` for
    /// a picture that failed, and a dict from its place to its exception.
    #[pyo3(signature = (paths, *, threshold, exclude = Vec::new(), workers = None))]
    fn tag_files<'py>(
        &self,
        py: Python<'py>,
        paths: Vec<PathBuf>,
        threshold: f64,
        exclude: Vec<String>,
        workers: Option<usize>,
    ) -> PyResult<(Vec<PictureTags>, Bound<'py, PyDict>)> {
        no_panic(|| {
            let workers = batch_threads(workers, paths.len())?;
            let exclude: HashSet<String> = exclude.into_iter().collect();
            let results = py.detach(|| {
                self.inner
                    .probabilities_files(&paths, workers)
                    .into_iter()
                    .map(|r| {
                        r.and_then(|p| guarded(|| Ok(self.inner.tags(&p, threshold, &exclude))))
                    })
                    .collect::<Vec<_>>()
            });
            let errors = PyDict::new(py);
            let mut tags = Vec::with_capacity(results.len());
            for (i, result) in results.into_iter().enumerate() {
                match result {
                    Ok(picked) => tags.push(Some(picked)),
                    Err(err) => {
                        tags.push(None);
                        errors.set_item(i, chain_error(py, err))?;
                    }
                }
            }
            Ok((tags, errors))
        })
    }
}

/// The ``libpixlstash`` Python module.
#[pymodule]
fn libpixlstash(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("InternalError", m.py().get_type::<InternalError>())?;
    m.add("Cancelled", m.py().get_type::<Cancelled>())?;
    m.add_class::<Cancel>()?;
    m.add_function(wrap_pyfunction!(clip_prepare_files, m)?)?;
    m.add_function(wrap_pyfunction!(clip_prepare_frames, m)?)?;
    m.add_function(wrap_pyfunction!(dhash, m)?)?;
    m.add_function(wrap_pyfunction!(decode, m)?)?;
    m.add_function(wrap_pyfunction!(gif_is_animated, m)?)?;
    m.add_function(wrap_pyfunction!(load_onnxruntime, m)?)?;
    m.add_class::<ClipImageModel>()?;
    m.add_class::<Wd14Model>()?;
    m.add_function(wrap_pyfunction!(read, m)?)?;
    m.add_function(wrap_pyfunction!(resize_pillow, m)?)?;
    m.add_function(wrap_pyfunction!(resize_area, m)?)?;
    m.add_function(wrap_pyfunction!(exif_transpose, m)?)?;
    m.add_function(wrap_pyfunction!(clip_preprocess, m)?)?;
    m.add_function(wrap_pyfunction!(wd14_preprocess, m)?)?;
    m.add_function(wrap_pyfunction!(clip_preprocess_batch, m)?)?;
    m.add_function(wrap_pyfunction!(wd14_preprocess_batch, m)?)?;
    Ok(())
}
