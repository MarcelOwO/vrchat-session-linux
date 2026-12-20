//! CPU operators for the shipped NCHW models, without TVM/OpenCL/BLAS binaries.
//! ndarray's default matrixmultiply backend handles matrix products. Everything
//! else, including input packing and the original image transform, is local.
use ndarray::{
    linalg::{general_mat_mul, general_mat_vec_mul},
    ArrayView1, ArrayView2, ArrayViewMut1, ArrayViewMut2,
};

pub const MAX_ELEMENTS: usize = 32 * 1024 * 1024;
const MAX_PRODUCTS: usize = 1 << 31;
pub const IMAGE_OUTPUTS: usize = 2 * 100 * 100;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Shape,
    Length,
    NonFinite,
    Allocation,
}

fn product(dims: &[usize]) -> Result<usize, Error> {
    dims.iter().try_fold(1usize, |acc, &dim| {
        acc.checked_mul(dim)
            .filter(|&n| dim != 0 && n <= MAX_ELEMENTS)
            .ok_or(Error::Shape)
    })
}

pub(crate) fn zeros<T: Default + Clone>(length: usize) -> Result<Vec<T>, Error> {
    let mut result = Vec::new();
    result
        .try_reserve_exact(length)
        .map_err(|_| Error::Allocation)?;
    result.resize(length, T::default());
    Ok(result)
}

pub(crate) fn all_finite(values: &[f32]) -> bool {
    // A non-short-circuit reduction lets LLVM vectorize the validation pass
    // over large dense weights. Every caller's values are still checked.
    values.iter().fold(0u32, |invalid, value| {
        invalid | u32::from(value.to_bits() & 0x7f80_0000 == 0x7f80_0000)
    }) == 0
}

/// Owned convolution scratch, reusable across layers and frames. Matrixmultiply
/// may additionally allocate its own packing buffers internally.
#[derive(Default)]
pub struct Workspace {
    patches: Vec<f32>,
    matrix: Vec<f32>,
}
impl Workspace {
    pub fn reserve_for(&mut self, op: Operator) -> Result<(), Error> {
        op.lengths()?;
        if let Operator::Conv([n, c, h, w, o, kh, kw]) = op {
            let rows = n * (h - kh + 1) * (w - kw + 1);
            if self.patches.len() < rows * c * kh * kw {
                self.patches = zeros(rows * c * kh * kw)?;
            }
            if self.matrix.len() < rows * o {
                self.matrix = zeros(rows * o)?;
            }
        }
        Ok(())
    }
    pub fn elements(&self) -> usize {
        self.patches.len() + self.matrix.len()
    }
}

#[derive(Clone, Copy, Debug)]
pub enum Operator {
    /// Batch, channels, height, width, outputs, kernel height, kernel width.
    Conv([usize; 7]),
    /// Batch, channels, height, width.
    Pool([usize; 4]),
    /// Rows, input features, output features.
    Dense([usize; 3]),
}

impl Operator {
    /// Exact element counts: input, weights, bias, output. Validate workspace
    /// and multiply bounds too, before any allocation or raw buffer access.
    pub fn lengths(self) -> Result<[usize; 4], Error> {
        match self {
            Self::Conv([n, c, h, w, o, kh, kw]) => {
                if kh == 0 || kw == 0 || h < kh || w < kw {
                    return Err(Error::Shape);
                }
                let (oh, ow) = (h - kh + 1, w - kw + 1);
                let patches = product(&[n, oh, ow, c, kh, kw])?;
                if patches.checked_mul(o).is_none_or(|p| p > MAX_PRODUCTS) {
                    return Err(Error::Shape);
                }
                Ok([
                    product(&[n, c, h, w])?,
                    product(&[o, c, kh, kw])?,
                    product(&[o])?,
                    product(&[n, o, oh, ow])?,
                ])
            }
            Self::Pool([n, c, h, w]) => {
                if h % 2 != 0 || w % 2 != 0 {
                    return Err(Error::Shape);
                }
                Ok([
                    product(&[n, c, h, w])?,
                    0,
                    0,
                    product(&[n, c, h / 2, w / 2])?,
                ])
            }
            Self::Dense([rows, features, outputs]) => {
                let weights = product(&[outputs, features])?;
                if weights.checked_mul(rows).is_none_or(|p| p > MAX_PRODUCTS) {
                    return Err(Error::Shape);
                }
                Ok([
                    product(&[rows, features])?,
                    weights,
                    product(&[outputs])?,
                    product(&[rows, outputs])?,
                ])
            }
        }
    }

    /// Matrices use finite float32 values and contiguous NCHW/OIHW storage.
    /// Each operation returns owned storage and never changes its inputs.
    pub fn run(
        self,
        input: &[f32],
        weight: &[f32],
        bias: &[f32],
        relu: bool,
    ) -> Result<Vec<f32>, Error> {
        let lengths = self.lengths()?;
        if [input.len(), weight.len(), bias.len()] != lengths[..3]
            || (relu && matches!(self, Self::Pool(_)))
        {
            return Err(Error::Length);
        }
        if !all_finite(input) || !all_finite(weight) || !all_finite(bias) {
            return Err(Error::NonFinite);
        }
        let mut result = zeros(lengths[3])?;
        let mut workspace = Workspace::default();
        workspace.reserve_for(self)?;
        self.run_owned(input, weight, bias, relu, &mut result, &mut workspace)?;
        Ok(result)
    }

    /// Internal model path: immutable weights were validated when loaded.
    /// Dimensions and input/output finiteness still get checked on every run.
    pub(crate) fn run_owned(
        self,
        input: &[f32],
        weight: &[f32],
        bias: &[f32],
        relu: bool,
        result: &mut [f32],
        workspace: &mut Workspace,
    ) -> Result<(), Error> {
        if [input.len(), weight.len(), bias.len(), result.len()] != self.lengths()? {
            return Err(Error::Length);
        }
        if !all_finite(input) {
            return Err(Error::NonFinite);
        }
        match self {
            Self::Conv(dims) => convolution(dims, input, weight, bias, result, workspace)?,
            Self::Pool(dims) => pool(dims, input, result),
            Self::Dense([rows, features, outputs]) => {
                matrix_bias(input, weight, bias, rows, features, outputs, result)?
            }
        }
        if relu {
            for value in &mut *result {
                // Preserve a NaN overflow for rejection instead of hiding it.
                if *value <= 0.0 {
                    *value = 0.0;
                }
            }
        }
        if !all_finite(result) {
            return Err(Error::NonFinite);
        }
        Ok(())
    }
}

fn matrix_bias(
    input: &[f32],
    weight: &[f32],
    bias: &[f32],
    rows: usize,
    features: usize,
    outputs: usize,
    values: &mut [f32],
) -> Result<(), Error> {
    let a = ArrayView2::from_shape((rows, features), input).map_err(|_| Error::Shape)?;
    let b = ArrayView2::from_shape((outputs, features), weight).map_err(|_| Error::Shape)?;
    if rows == 1 {
        // A single image's dense layer is a matrix-vector product. Routing it
        // through GEMM unnecessarily packs the 500x25600 weight matrix.
        let x = ArrayView1::from(input);
        let mut y = ArrayViewMut1::from(&mut values[..]);
        general_mat_vec_mul(1.0, &b, &x, 0.0, &mut y);
    } else {
        let mut c =
            ArrayViewMut2::from_shape((rows, outputs), &mut *values).map_err(|_| Error::Shape)?;
        general_mat_mul(1.0, &a, &b.t(), 0.0, &mut c);
    }
    // Bias is a separate float32 addition, as in the source graph.
    for row in values.chunks_exact_mut(outputs) {
        for (value, &addend) in row.iter_mut().zip(bias) {
            *value += addend;
        }
    }
    Ok(())
}

fn convolution(
    [n, c, h, w, o, kh, kw]: [usize; 7],
    input: &[f32],
    weight: &[f32],
    bias: &[f32],
    result: &mut [f32],
    workspace: &mut Workspace,
) -> Result<(), Error> {
    let (oh, ow) = (h - kh + 1, w - kw + 1);
    let features = c * kh * kw;
    let patches = workspace
        .patches
        .get_mut(..n * oh * ow * features)
        .ok_or(Error::Length)?;
    let matrix = workspace
        .matrix
        .get_mut(..n * oh * ow * o)
        .ok_or(Error::Length)?;
    let mut at = 0;
    for batch in 0..n {
        for y in 0..oh {
            for x in 0..ow {
                for channel in 0..c {
                    for dy in 0..kh {
                        let start = ((batch * c + channel) * h + y + dy) * w + x;
                        patches[at..at + kw].copy_from_slice(&input[start..start + kw]);
                        at += kw;
                    }
                }
            }
        }
    }
    matrix_bias(patches, weight, bias, n * oh * ow, features, o, matrix)?;
    for batch in 0..n {
        for channel in 0..o {
            for pixel in 0..oh * ow {
                result[(batch * o + channel) * oh * ow + pixel] =
                    matrix[(batch * oh * ow + pixel) * o + channel];
            }
        }
    }
    Ok(())
}

fn pool([n, c, h, w]: [usize; 4], input: &[f32], result: &mut [f32]) {
    let (oh, ow) = (h / 2, w / 2);
    for plane in 0..n * c {
        for y in 0..oh {
            for x in 0..ow {
                let at = plane * h * w + 2 * y * w + 2 * x;
                let values = [input[at], input[at + 1], input[at + w], input[at + w + 1]];
                let mut maximum = values[0];
                for &value in &values[1..] {
                    if value >= maximum {
                        maximum = value;
                    }
                }
                result[(plane * oh + y) * ow + x] = maximum;
            }
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub enum ImageLayout {
    Eye,
    Lip,
}

impl ImageLayout {
    pub fn size(self) -> usize {
        match self {
            Self::Eye => 100,
            Self::Lip => 400,
        }
    }

    /// Packed grayscale -> median5 (replicate at outer borders, across seam)
    /// -> split -> fixed cubic resize -> uint8 saturation -> float32/255 NCHW.
    pub fn preprocess(self, input: &[u8]) -> Result<Vec<f32>, Error> {
        let mut filtered = zeros(2 * self.size() * self.size())?;
        let mut output = zeros(IMAGE_OUTPUTS)?;
        self.preprocess_into(input, &mut filtered, &mut output)?;
        Ok(output)
    }

    pub fn preprocess_into(
        self,
        input: &[u8],
        filtered: &mut [u8],
        output: &mut [f32],
    ) -> Result<(), Error> {
        let size = self.size();
        let width = 2 * size;
        if input.len() != size * width
            || filtered.len() != input.len()
            || output.len() != IMAGE_OUTPUTS
        {
            return Err(Error::Length);
        }
        median5(input, width, size, filtered);
        let scale = 1.0_f32 / 255.0;
        for channel in 0..2 {
            for y in 0..100 {
                for x in 0..100 {
                    let value = match self {
                        Self::Eye => filtered[y * width + channel * size + x],
                        Self::Lip => {
                            const COEFF: [i32; 4] = [-192, 1216, 1216, -192];
                            let mut terms = [0.0f32; 4];
                            for dy in 0..4 {
                                let at = (4 * y + dy) * width + channel * size + 4 * x;
                                let horizontal: i32 = (0..4)
                                    .map(|dx| i32::from(filtered[at + dx]) * COEFF[dx])
                                    .sum();
                                terms[dy] = horizontal as f32 * (COEFF[dy] as f32 / 4_194_304.0);
                            }
                            let total = ((terms[0] + terms[1]) + terms[2]) + terms[3];
                            total.round_ties_even().clamp(0.0, 255.0) as u8
                        }
                    };
                    output[(channel * 100 + y) * 100 + x] = f32::from(value) * scale;
                }
            }
        }
        Ok(())
    }
}

fn median5(input: &[u8], width: usize, height: usize, output: &mut [u8]) {
    for y in 0..height {
        let rows: [usize; 5] =
            std::array::from_fn(|i| (y + i).saturating_sub(2).min(height - 1) * width);
        let mut histogram = [0i32; 256];
        for row in rows {
            for dx in 0usize..5 {
                histogram[input[row + dx.saturating_sub(2)] as usize] += 1;
            }
        }
        let mut median = 0;
        let mut below = 0;
        while below + histogram[median] <= 12 {
            below += histogram[median];
            median += 1;
        }
        for x in 0..width {
            output[y * width + x] = median as u8;
            if x + 1 == width {
                break;
            }
            for row in rows {
                let old = input[row + x.saturating_sub(2)] as usize;
                let new = input[row + (x + 3).min(width - 1)] as usize;
                histogram[old] -= 1;
                histogram[new] += 1;
                if old < median {
                    below -= 1;
                }
                if new < median {
                    below += 1;
                }
            }
            while below > 12 {
                median -= 1;
                below -= histogram[median];
            }
            while below + histogram[median] <= 12 {
                below += histogram[median];
                median += 1;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bounds_precede_allocation() {
        for op in [
            Operator::Conv([1, 1, 2, 2, 1, 3, 3]),
            Operator::Pool([1, 1, 3, 4]),
            Operator::Dense([usize::MAX, 2, 2]),
        ] {
            assert_eq!(op.lengths(), Err(Error::Shape));
        }
        assert_eq!(
            Operator::Dense([1, 2, 1]).run(&[1.0, 2.0], &[1.0, f32::NAN], &[0.0], false),
            Err(Error::NonFinite)
        );
    }

    #[test]
    fn dense_bias_and_relu_are_separate() {
        let op = Operator::Dense([2, 2, 1]);
        assert_eq!(
            op.run(&[1.0, 2.0, 3.0, 4.0], &[2.0, -3.0], &[1.0], false)
                .unwrap(),
            [-3.0, -5.0]
        );
        assert_eq!(
            op.run(&[1.0, 2.0, 3.0, 4.0], &[2.0, -3.0], &[1.0], true)
                .unwrap(),
            [0.0, 0.0]
        );
    }

    #[test]
    fn median_replicates_borders_and_keeps_packed_seam() {
        let input = (0..8 * 9)
            .map(|i| ((i * 67 + i * i * 17) % 256) as u8)
            .collect::<Vec<_>>();
        let mut actual = vec![0u8; input.len()];
        median5(&input, 8, 9, &mut actual);
        for y in 0usize..9 {
            for x in 0usize..8 {
                let mut values = [0u8; 25];
                for dy in 0..5 {
                    for dx in 0..5 {
                        values[dy * 5 + dx] = input[(y + dy).saturating_sub(2).min(8) * 8
                            + (x + dx).saturating_sub(2).min(7)];
                    }
                }
                values.sort_unstable();
                assert_eq!(actual[y * 8 + x], values[12]);
            }
        }
    }
}
