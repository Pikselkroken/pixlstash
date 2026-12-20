//! The inner loops that the compiler turns into vector instructions, built
//! twice on x86-64: once for every x86-64 CPU, and once for CPUs with AVX2,
//! chosen when the program runs.
//!
//! Every kernel here sums integers. Integer addition gives the same result in
//! any order, so the vector versions give exactly the bytes the scalar code
//! and Pillow give. Nothing here touches floats.
//!
//! The base x86-64 instruction set (SSE2) has no 32-bit vector multiply, and
//! these loops are mostly 32-bit multiplies, so AVX2 roughly halves them. A
//! wheel built for AVX2 only would not start on older CPUs, which is why the
//! choice is made at run time. ARM's base set (NEON) has the multiply, so
//! there is only one build there.

/// The instruction sets this CPU offers, as far as these kernels care.
///
/// The field is private, so [`Isa::detect`] is the only way to get an `Isa`
/// that says AVX2 is there. That is what makes the `unsafe` calls below sound.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Isa {
    avx2: bool,
}

impl Isa {
    /// Ask the CPU. The standard library caches the answer, so this is cheap,
    /// but callers still take it once per pass, outside their loops.
    pub(crate) fn detect() -> Isa {
        #[cfg(target_arch = "x86_64")]
        {
            Isa {
                avx2: std::is_x86_feature_detected!("avx2"),
            }
        }
        #[cfg(not(target_arch = "x86_64"))]
        {
            Isa { avx2: false }
        }
    }

    /// The portable kernels only, whatever the CPU has. For tests that check
    /// both builds give the same answer.
    #[cfg(test)]
    pub(crate) fn portable() -> Isa {
        Isa { avx2: false }
    }

    /// `pixels . weights`, `LANES` lanes at a time: lane `j` sums the products
    /// at positions `j`, `j + LANES`, `j + 2 * LANES` and so on. Both slices
    /// hold a whole number of `LANES`-long chunks.
    #[inline]
    pub(crate) fn dot<const LANES: usize>(self, pixels: &[u8], weights: &[i32]) -> [i32; LANES] {
        #[cfg(target_arch = "x86_64")]
        if self.avx2 {
            // SAFETY: `avx2` is true only when the CPU reported AVX2 (see
            // `Isa`), which is all `dot_avx2` needs.
            return unsafe { dot_avx2::<LANES>(pixels, weights) };
        }
        dot_portable::<LANES>(pixels, weights)
    }

    /// `acc[i] += row[i] * weight` for every `i`.
    #[inline]
    pub(crate) fn mul_add_row(self, acc: &mut [i32], row: &[u8], weight: i32) {
        #[cfg(target_arch = "x86_64")]
        if self.avx2 {
            // SAFETY: as in `dot`.
            unsafe { mul_add_row_avx2(acc, row, weight) };
            return;
        }
        mul_add_row_portable(acc, row, weight);
    }
}

/// The body of [`Isa::dot`], inlined into each build.
///
/// It has to be its own small function: inlined into a resize's big pixel
/// loop, LLVM unrolls it into scalar multiplies instead of vectorising it.
#[inline(always)]
fn dot_body<const LANES: usize>(pixels: &[u8], weights: &[i32]) -> [i32; LANES] {
    debug_assert_eq!(pixels.len(), weights.len());
    debug_assert_eq!(pixels.len() % LANES, 0);
    let mut acc = [0i32; LANES];
    for (p, w) in pixels
        .as_chunks::<LANES>()
        .0
        .iter()
        .zip(weights.as_chunks::<LANES>().0)
    {
        for j in 0..LANES {
            acc[j] = acc[j].wrapping_add(i32::from(p[j]).wrapping_mul(w[j]));
        }
    }
    acc
}

#[inline(never)]
fn dot_portable<const LANES: usize>(pixels: &[u8], weights: &[i32]) -> [i32; LANES] {
    dot_body::<LANES>(pixels, weights)
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
#[inline(never)]
fn dot_avx2<const LANES: usize>(pixels: &[u8], weights: &[i32]) -> [i32; LANES] {
    dot_body::<LANES>(pixels, weights)
}

/// The body of [`Isa::mul_add_row`].
#[inline(always)]
fn mul_add_row_body(acc: &mut [i32], row: &[u8], weight: i32) {
    for (a, &v) in acc.iter_mut().zip(row) {
        *a = a.wrapping_add(i32::from(v).wrapping_mul(weight));
    }
}

#[inline(never)]
fn mul_add_row_portable(acc: &mut [i32], row: &[u8], weight: i32) {
    mul_add_row_body(acc, row, weight);
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
#[inline(never)]
fn mul_add_row_avx2(acc: &mut [i32], row: &[u8], weight: i32) {
    mul_add_row_body(acc, row, weight);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn samples(n: usize, seed: u32) -> (Vec<u8>, Vec<i32>) {
        let mut s = seed;
        let mut next = || {
            s = s.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
            s
        };
        let pixels = (0..n).map(|_| (next() >> 24) as u8).collect();
        // Weights of Pillow's size and both signs.
        let weights = (0..n).map(|_| (next() >> 9) as i32 - (1 << 22)).collect();
        (pixels, weights)
    }

    #[test]
    fn dot_matches_a_plain_sum_on_every_build() {
        let (pixels, weights) = samples(24 * 9, 7);
        let mut expected = [0i32; 24];
        for (i, (&p, &w)) in pixels.iter().zip(&weights).enumerate() {
            expected[i % 24] = expected[i % 24].wrapping_add(i32::from(p) * w);
        }
        assert_eq!(Isa::portable().dot::<24>(&pixels, &weights), expected);
        assert_eq!(Isa::detect().dot::<24>(&pixels, &weights), expected);
    }

    #[test]
    fn mul_add_row_matches_a_plain_loop_on_every_build() {
        let (row, _) = samples(1001, 3);
        let weight = -1_234_567;
        let start: Vec<i32> = (0..1001).map(|i| i * 4099).collect();
        let expected: Vec<i32> = start
            .iter()
            .zip(&row)
            .map(|(&a, &v)| a.wrapping_add(i32::from(v) * weight))
            .collect();
        for isa in [Isa::portable(), Isa::detect()] {
            let mut acc = start.clone();
            isa.mul_add_row(&mut acc, &row, weight);
            assert_eq!(acc, expected);
        }
    }
}
