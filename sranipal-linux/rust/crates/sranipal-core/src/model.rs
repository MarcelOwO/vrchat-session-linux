//! Owned, hash-pinned executors for the two supplied SRanipal 1.3.1.1 models.
//! This is deliberately not a general TVM graph runtime.
mod params;
use crate::inference::{self, all_finite, zeros, ImageLayout, Operator, Workspace, IMAGE_OUTPUTS};
pub use params::MAX_BYTES as MAX_PARAMETER_BYTES;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
pub const MAX_GRAPH_BYTES: usize = 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    Identity,
    Graph,
    Parameters,
    Length,
    NonFinite,
    Allocation,
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "model {self:?} error")
    }
}
impl std::error::Error for Error {}
impl From<inference::Error> for Error {
    fn from(e: inference::Error) -> Self {
        match e {
            inference::Error::NonFinite => Self::NonFinite,
            inference::Error::Allocation => Self::Allocation,
            _ => Self::Length,
        }
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Eye,
    Lip,
}
impl Kind {
    pub fn layout(self) -> ImageLayout {
        match self {
            Self::Eye => ImageLayout::Eye,
            Self::Lip => ImageLayout::Lip,
        }
    }
    pub fn outputs(self) -> usize {
        match self {
            Self::Eye => 5,
            Self::Lip => 30,
        }
    }
    pub fn hashes(self) -> (&'static str, &'static str) {
        match self {
            Self::Eye => (
                "c27943619e891faaa4047fa06e5f9ba65de36e83c751a52730a0344a53fa1859",
                "bac8013e0423068924f190a1de44afd5e1dd0c7c10d1d394926e46fc1b075ded",
            ),
            Self::Lip => (
                "a6f67367ab081a0b2e0887802741ea5fe0b0d5a523c5ba938e38619667ecaa83",
                "45d8f94445c8dc727e13fff30048453894e1b931c2affe74d1b75ff214755b28",
            ),
        }
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Graph {
    nodes: Vec<Node>,
    arg_nodes: Vec<usize>,
    node_row_ptr: Vec<usize>,
    heads: Vec<[usize; 3]>,
    attrs: Attributes,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Attributes {
    shape: (String, Vec<Vec<usize>>),
    dtype: (String, Vec<u32>),
    dltype: (String, Vec<String>),
    storage_id: (String, Vec<usize>),
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Node {
    op: String,
    name: String,
    inputs: Vec<[usize; 3]>,
    attrs: Option<Kernel>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Kernel {
    func_name: String,
    flatten_data: String,
    num_inputs: String,
    num_outputs: String,
}
#[derive(Clone, Copy)]
enum Step {
    Input,
    Parameter,
    Alias(usize),
    Compute {
        op: Operator,
        args: [usize; 3],
        relu: bool,
    },
}
struct Slot {
    values: Vec<f32>,
    step: Step,
}

/// Weights are private and immutable after construction. Each model owns its
/// input, activations and scratch. Calls require exclusive access to the model.
pub struct Model {
    kind: Kind,
    slots: Vec<Slot>,
    workspace: Workspace,
    filtered: Vec<u8>,
    runs: u64,
    parameter_elements: usize,
}
impl Model {
    pub fn load(kind: Kind, graph: &[u8], parameters: &[u8]) -> Result<Self, Error> {
        if graph.len() > MAX_GRAPH_BYTES || parameters.len() > MAX_PARAMETER_BYTES {
            return Err(Error::Length);
        }
        let (g, p) = kind.hashes();
        if format!("{:x}", Sha256::digest(graph)) != g
            || format!("{:x}", Sha256::digest(parameters)) != p
        {
            return Err(Error::Identity);
        }
        Self::compile(kind, graph, parameters)
    }
    fn compile(kind: Kind, graph: &[u8], parameters: &[u8]) -> Result<Self, Error> {
        let graph: Graph = serde_json::from_slice(graph).map_err(|_| Error::Graph)?;
        let mut tensors = params::parse(parameters)?;
        let n = graph.nodes.len();
        let attrs = &graph.attrs;
        if n != 20
            || graph.node_row_ptr != (0..=n).collect::<Vec<_>>()
            || graph.heads != [[19, 0, 0]]
            || graph.arg_nodes != [0, 1, 2, 5, 6, 9, 10, 13, 14, 17, 18]
            || attrs.shape.0 != "list_shape"
            || attrs.dtype.0 != "list_int"
            || attrs.dltype.0 != "list_str"
            || attrs.storage_id.0 != "list_int"
            || attrs.shape.1.len() != n
            || attrs.dtype.1 != vec![0; n]
            || attrs.dltype.1 != vec!["float32"; n]
            || attrs.storage_id.1
                != [
                    5, 6, 7, 0, 1, 8, 9, 0, 1, 10, 11, 0, 1, 12, 13, 2, 3, 14, 15, 4,
                ]
        {
            return Err(Error::Graph);
        }
        let shapes = &attrs.shape.1;
        if shapes[0] != [1, 2, 100, 100] || shapes[19] != [1, kind.outputs()] || tensors.len() != 10
        {
            return Err(Error::Graph);
        }
        let mut slots: Vec<Slot> = Vec::new();
        let mut names = BTreeSet::new();
        let mut workspace = Workspace::default();
        let mut parameter_elements = 0;
        for (i, node) in graph.nodes.iter().enumerate() {
            if node.name.is_empty() || node.name.len() > 4096 || !names.insert(&node.name) {
                return Err(Error::Graph);
            }
            let shape = &shapes[i];
            if shape.is_empty() || shape.len() > 4 {
                return Err(Error::Graph);
            }
            let length = shape
                .iter()
                .try_fold(1usize, |n, &d| {
                    n.checked_mul(d)
                        .filter(|&v| d > 0 && v <= inference::MAX_ELEMENTS)
                })
                .ok_or(Error::Graph)?;
            let (step, values) = if node.op == "null" {
                if !node.inputs.is_empty() || node.attrs.is_some() || !graph.arg_nodes.contains(&i)
                {
                    return Err(Error::Graph);
                }
                if i == 0 {
                    if node.name != "data" {
                        return Err(Error::Graph);
                    }
                    (Step::Input, zeros(length)?)
                } else {
                    let tensor = tensors.remove(&node.name).ok_or(Error::Graph)?;
                    if tensor.shape != *shape {
                        return Err(Error::Graph);
                    }
                    parameter_elements += tensor.values.len();
                    (Step::Parameter, tensor.values)
                }
            } else {
                if node.op != "tvm_op" || graph.arg_nodes.contains(&i) {
                    return Err(Error::Graph);
                }
                let k = node.attrs.as_ref().ok_or(Error::Graph)?;
                let count = node.inputs.len();
                if count == 0
                    || count > 3
                    || k.flatten_data != "0"
                    || k.num_inputs != count.to_string()
                    || k.num_outputs != "1"
                {
                    return Err(Error::Graph);
                }
                let mut args = [0usize; 3];
                for (dest, &[idx, out, version]) in args.iter_mut().zip(&node.inputs) {
                    if idx >= i || out != 0 || version != 0 {
                        return Err(Error::Graph);
                    }
                    *dest = resolve(&slots, idx);
                }
                let input = &shapes[node.inputs[0][0]];
                let (op, relu) = match k.func_name.as_str() {
                    "fuse_flatten_flatten" | "fuse_flatten" => {
                        if count != 1
                            || shape != &[input[0], input.iter().product::<usize>() / input[0]]
                        {
                            return Err(Error::Graph);
                        }
                        slots.push(Slot {
                            step: Step::Alias(args[0]),
                            values: Vec::new(),
                        });
                        continue;
                    }
                    "fuse_conv2d_relu" | "fuse_conv2d_relu_1" | "fuse_conv2d_relu_2" => {
                        if count != 3 || input.len() != 4 {
                            return Err(Error::Graph);
                        }
                        let w = &shapes[node.inputs[1][0]];
                        if w.len() != 4
                            || w[1] != input[1]
                            || input[2] < w[2]
                            || input[3] < w[3]
                            || shape != &[input[0], w[0], input[2] - w[2] + 1, input[3] - w[3] + 1]
                        {
                            return Err(Error::Graph);
                        }
                        (
                            Operator::Conv([
                                input[0], input[1], input[2], input[3], w[0], w[2], w[3],
                            ]),
                            true,
                        )
                    }
                    "fuse_max_pool2d" | "fuse_max_pool2d_1" => {
                        if count != 1
                            || input.len() != 4
                            || shape != &[input[0], input[1], input[2] / 2, input[3] / 2]
                        {
                            return Err(Error::Graph);
                        }
                        (Operator::Pool(input[..].try_into().unwrap()), false)
                    }
                    "fuse_dense" | "fuse_dense_relu" => {
                        if count != 3 || input.len() != 2 {
                            return Err(Error::Graph);
                        }
                        let w = &shapes[node.inputs[1][0]];
                        if w.len() != 2 || w[1] != input[1] || shape != &[input[0], w[0]] {
                            return Err(Error::Graph);
                        }
                        (
                            Operator::Dense([input[0], input[1], w[0]]),
                            k.func_name == "fuse_dense_relu",
                        )
                    }
                    _ => return Err(Error::Graph),
                };
                let lens = op.lengths()?;
                if slots[args[0]].values.len() != lens[0] || length != lens[3] {
                    return Err(Error::Graph);
                }
                if count == 3 {
                    for j in 1..3 {
                        if !matches!(slots[args[j]].step, Step::Parameter)
                            || slots[args[j]].values.len() != lens[j]
                        {
                            return Err(Error::Graph);
                        }
                    }
                    if shapes[node.inputs[2][0]] != [lens[2]] {
                        return Err(Error::Graph);
                    }
                }
                workspace.reserve_for(op)?;
                (Step::Compute { op, args, relu }, zeros(length)?)
            };
            slots.push(Slot { step, values });
        }
        if !tensors.is_empty() {
            return Err(Error::Graph);
        }
        Ok(Self {
            kind,
            slots,
            workspace,
            filtered: zeros(2 * kind.layout().size().pow(2))?,
            runs: 0,
            parameter_elements,
        })
    }
    pub fn kind(&self) -> Kind {
        self.kind
    }
    /// kind, input count, output count, parameter tensors/elements, owned f32
    /// working elements, image scratch bytes, successful runs. Matrixmultiply's
    /// internal transient packing allocations are not included.
    pub fn info(&self) -> [u64; 8] {
        [
            if self.kind == Kind::Eye { 1 } else { 2 },
            IMAGE_OUTPUTS as u64,
            self.kind.outputs() as u64,
            10,
            self.parameter_elements as u64,
            (self
                .slots
                .iter()
                .filter(|s| !matches!(s.step, Step::Parameter))
                .map(|s| s.values.len())
                .sum::<usize>()
                + self.workspace.elements()) as u64,
            self.filtered.len() as u64,
            self.runs,
        ]
    }
    pub fn run(&mut self, input: &[f32]) -> Result<&[f32], Error> {
        if input.len() != IMAGE_OUTPUTS {
            return Err(Error::Length);
        }
        if !all_finite(input) {
            return Err(Error::NonFinite);
        }
        self.slots[0].values.copy_from_slice(input);
        self.evaluate()
    }
    pub fn image(&mut self, input: &[u8]) -> Result<&[f32], Error> {
        self.kind
            .layout()
            .preprocess_into(input, &mut self.filtered, &mut self.slots[0].values)?;
        self.evaluate()
    }
    fn evaluate(&mut self) -> Result<&[f32], Error> {
        for i in 1..self.slots.len() {
            let (prior, current) = self.slots.split_at_mut(i);
            if let Step::Compute { op, args, relu } = current[0].step {
                let weight = if matches!(op, Operator::Pool(_)) {
                    &[][..]
                } else {
                    &prior[args[1]].values
                };
                let bias = if matches!(op, Operator::Pool(_)) {
                    &[][..]
                } else {
                    &prior[args[2]].values
                };
                op.run_owned(
                    &prior[args[0]].values,
                    weight,
                    bias,
                    relu,
                    &mut current[0].values,
                    &mut self.workspace,
                )?;
            }
        }
        self.runs = self.runs.saturating_add(1);
        Ok(&self.slots[19].values)
    }
}
fn resolve(slots: &[Slot], mut i: usize) -> usize {
    while let Step::Alias(source) = slots[i].step {
        i = source;
    }
    i
}

#[cfg(test)]
mod tests {
    use super::*;
    fn assets() -> (Vec<u8>, Vec<u8>) {
        let dir = crate::model_test_assets::root().join("model/EyePrediction");
        (
            std::fs::read(dir.join("00-0000.params_opencl.json")).unwrap(),
            std::fs::read(dir.join("00-0000.params_opencl.params")).unwrap(),
        )
    }
    #[test]
    #[cfg_attr(
        not(feature = "model-tests"),
        ignore = "requires local SRanipal models"
    )]
    fn validates_graph_edges_types_heads_and_identity() {
        let (g, p) = assets();
        let json: serde_json::Value = serde_json::from_slice(&g).unwrap();
        for (pointer, value) in [
            ("/nodes/3/inputs/0/0", serde_json::json!(3)),
            ("/nodes/3/inputs/0/1", serde_json::json!(1)),
            (
                "/nodes/3/attrs/func_name",
                serde_json::json!("not_a_kernel"),
            ),
            ("/nodes/12/attrs/num_inputs", serde_json::json!("3")),
            ("/attrs/shape/1/13/1", serde_json::json!(25599)),
            ("/attrs/dtype/1/1", serde_json::json!(1)),
            ("/heads/0/0", serde_json::json!(0)),
            ("/node_row_ptr/2", serde_json::json!(1)),
        ] {
            let mut bad = json.clone();
            *bad.pointer_mut(pointer).unwrap() = value;
            let bytes = serde_json::to_vec(&bad).unwrap();
            assert!(Model::compile(Kind::Eye, &bytes, &p).is_err(), "{pointer}");
            assert!(matches!(
                Model::load(Kind::Eye, &bytes, &p),
                Err(Error::Identity)
            ));
        }
        let duplicate = String::from_utf8(g.clone())
            .unwrap()
            .replacen('{', "{\"nodes\":[],", 1);
        assert!(Model::compile(Kind::Eye, duplicate.as_bytes(), &p).is_err());
        let mut unknown = json;
        unknown["unused"] = serde_json::json!(0);
        assert!(Model::compile(Kind::Eye, &serde_json::to_vec(&unknown).unwrap(), &p).is_err());
        assert!(matches!(
            Model::load(Kind::Lip, &g, &p),
            Err(Error::Identity)
        ));
    }
    #[test]
    #[cfg_attr(
        not(feature = "model-tests"),
        ignore = "requires local SRanipal models"
    )]
    fn reuse_buffers_recover_from_overflow_and_own_outputs() {
        let (g, p) = assets();
        let mut model = Model::load(Kind::Eye, &g, &p).unwrap();
        drop(g);
        drop(p);
        let pointers = model
            .slots
            .iter()
            .map(|s| s.values.as_ptr())
            .collect::<Vec<_>>();
        let x = vec![0.0; 20000];
        let expected = model.run(&x).unwrap().to_vec();
        assert_eq!(model.info()[7], 1);
        assert!(matches!(
            model.run(&vec![f32::MAX; 20000]),
            Err(Error::NonFinite)
        ));
        assert_eq!(model.info()[7], 1);
        assert_eq!(model.run(&x).unwrap(), expected);
        assert_eq!(model.image(&vec![0u8; 20000]).unwrap(), expected);
        assert_eq!(model.info()[7], 3);
        assert_eq!(
            pointers,
            model
                .slots
                .iter()
                .map(|s| s.values.as_ptr())
                .collect::<Vec<_>>()
        );
    }
}
