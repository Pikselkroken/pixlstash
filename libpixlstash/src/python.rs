//! The Python module: numpy arrays in, numpy arrays out.
//!
//! An image is a `uint8` array of shape `(height, width)` for grey,
//! `(height, width, 3)` for RGB or `(height, width, 4)` for RGBA, in any
//! memory layout. Each function
//! releases the GIL while it works, so loader threads run in parallel.
//!
//! The `_batch` functions prepare many pictures at once, one picture per
//! thread at a time. That is where the threads go: one picture's work is
//! small and already uses vector instructions, and pictures are independent,
//! so running several side by side scales with the cores and needs no
//! coordination inside a picture.

use std::num::NonZeroUsize;
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering};

use numpy::{PyArray1, PyArrayDyn, PyArrayMethods, PyReadonlyArrayDyn, PyUntypedArrayMethods};
use pyo3::exceptions::{PyMemoryError, PyValueError};
use pyo3::prelude::*;

use crate::image::{Image, ImageError, check_size};
use crate::{opencv, orient, pillow, preprocess};

fn value_error(err: ImageError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

/// Copy a numpy array into an [`Image`], and say whether it had a channel
/// axis, so the result can be given back in the same shape.
fn to_image(array: &PyReadonlyArrayDyn<'_, u8>) -> PyResult<(Image, bool)> {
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
    // A contiguous array is copied in one go; any other view is read in
    // logical order, so a reversed or sliced view works too.
    let data: Vec<u8> = match array.as_slice() {
        Ok(slice) => slice.to_vec(),
        Err(_) => array.as_array().iter().copied().collect(),
    };
    let image = Image::new(width, height, channels, data).map_err(value_error)?;
    Ok((image, has_axis))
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
    image: PyReadonlyArrayDyn<'py, u8>,
    width: usize,
    height: usize,
    filter: &str,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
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
            Some(filter) => pillow::resize(&img, width, height, filter),
            None => pillow::resize_nearest(&img, width, height),
        })
        .map_err(value_error)?;
    to_array(py, out, axis)
}

/// Resize as ``cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)``.
#[pyfunction]
fn resize_area<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (img, axis) = to_image(&image)?;
    let out = py
        .detach(|| opencv::resize_area(&img, width, height))
        .map_err(value_error)?;
    to_array(py, out, axis)
}

/// Turn the image upright for an EXIF orientation of 1 to 8, as
/// ``ImageOps.exif_transpose`` does.
#[pyfunction]
fn exif_transpose<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    orientation: u16,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (img, axis) = to_image(&image)?;
    let out = py
        .detach(|| orient::exif_transpose(&img, orientation))
        .map_err(value_error)?;
    to_array(py, out, axis)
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
    image: PyReadonlyArrayDyn<'py, u8>,
    nearest: bool,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    let (img, _) = to_image(&image)?;
    let out = py
        .detach(|| preprocess::clip_preprocess(&img, nearest))
        .map_err(value_error)?;
    let side = preprocess::CLIP_IMAGE_SIZE;
    to_float_array(py, out, vec![3, side, side])
}

/// WD14's preprocessing of an RGB image: a ``float32`` BGR array of shape
/// ``(size, size, 3)``.
#[pyfunction]
#[pyo3(signature = (image, size = preprocess::WD14_IMAGE_SIZE))]
fn wd14_preprocess<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    size: usize,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    let (img, _) = to_image(&image)?;
    let out = py
        .detach(|| preprocess::wd14_preprocess(&img, size))
        .map_err(value_error)?;
    to_float_array(py, out, vec![size, size, 3])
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
/// and prepares it without the GIL. So the pictures are not all copied up
/// front, and memory grows by one picture per thread, not by the batch.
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
    F: Fn(usize, &Image) -> Result<Vec<f32>, ImageError> + Sync,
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
                        loop {
                            let i = next.fetch_add(1, Ordering::Relaxed);
                            if i >= n {
                                break;
                            }
                            if failure.lock().unwrap_or_else(|e| e.into_inner()).is_some() {
                                break;
                            }
                            let prepared = Python::attach(|py| {
                                let array =
                                    images[i].bind(py).extract::<PyReadonlyArrayDyn<'_, u8>>()?;
                                to_image(&array)
                            })
                            .and_then(|(img, _)| work(i, &img).map_err(value_error))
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
            // the cause.
            let named = PyValueError::new_err(format!("picture {i}: {err}"));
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
    check_size(size, size).map_err(value_error)?;
    let out = run_batch(py, &images, size * size * 3, threads, |_, img| {
        preprocess::wd14_preprocess(img, size)
    })?;
    to_float_array(py, out, vec![images.len(), size, size, 3])
}

/// The ``libpixlstash`` Python module.
#[pymodule]
fn libpixlstash(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(resize_pillow, m)?)?;
    m.add_function(wrap_pyfunction!(resize_area, m)?)?;
    m.add_function(wrap_pyfunction!(exif_transpose, m)?)?;
    m.add_function(wrap_pyfunction!(clip_preprocess, m)?)?;
    m.add_function(wrap_pyfunction!(wd14_preprocess, m)?)?;
    m.add_function(wrap_pyfunction!(clip_preprocess_batch, m)?)?;
    m.add_function(wrap_pyfunction!(wd14_preprocess_batch, m)?)?;
    Ok(())
}
