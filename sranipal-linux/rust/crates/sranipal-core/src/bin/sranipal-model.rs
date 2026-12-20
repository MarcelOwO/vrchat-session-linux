//! Offline model evaluator: no Python, device I/O, TVM, or vendor DLL loading.
use sranipal_core::model::{Kind, Model, MAX_GRAPH_BYTES, MAX_PARAMETER_BYTES};
use std::{collections::BTreeMap, io::Read, path::Path};
fn read(path: &Path, max: usize) -> Result<Vec<u8>, Box<dyn std::error::Error>> {
    let mut bytes = Vec::new();
    std::fs::File::open(path)?
        .take(max as u64 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > max {
        return Err("file exceeds permitted size".into());
    }
    Ok(bytes)
}
fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = BTreeMap::new();
    let mut iter = std::env::args().skip(1);
    while let Some(key) = iter.next() {
        if key == "--help" {
            println!("sranipal-model --model eye|lip --graph FILE --params FILE [--input LE_FLOAT32_FILE | --image GRAYSCALE_FILE | --synthetic zeros]");
            return Ok(());
        }
        if ![
            "--model",
            "--graph",
            "--params",
            "--input",
            "--image",
            "--synthetic",
        ]
        .contains(&key.as_str())
        {
            return Err(format!("unknown option: {key}").into());
        }
        let value = iter.next().ok_or("missing option value")?;
        if args.insert(key, value).is_some() {
            return Err("duplicate option".into());
        }
    }
    let get = |key: &str| {
        args.get(key)
            .map(String::as_str)
            .ok_or_else(|| format!("missing {key}"))
    };
    let kind = match get("--model")? {
        "eye" => Kind::Eye,
        "lip" => Kind::Lip,
        _ => return Err("model must be eye or lip".into()),
    };
    if ["--input", "--image", "--synthetic"]
        .iter()
        .filter(|k| args.contains_key(**k))
        .count()
        != 1
    {
        return Err("choose exactly one input mode".into());
    }
    let graph = read(Path::new(get("--graph")?), MAX_GRAPH_BYTES)?;
    let params = read(Path::new(get("--params")?), MAX_PARAMETER_BYTES)?;
    let mut model = Model::load(kind, &graph, &params)?;
    drop(params);
    drop(graph);
    let output = if let Some(path) = args.get("--image") {
        model
            .image(&read(Path::new(path), 2 * kind.layout().size().pow(2))?)?
            .to_vec()
    } else {
        let input = if let Some(path) = args.get("--input") {
            let bytes = read(Path::new(path), 20000 * 4)?;
            if bytes.len() != 20000 * 4 {
                return Err("input must be 20000 little-endian f32 values".into());
            }
            bytes
                .as_chunks::<4>()
                .0
                .iter()
                .map(|v| f32::from_le_bytes(*v))
                .collect()
        } else {
            if get("--synthetic")? != "zeros" {
                return Err("synthetic must be zeros".into());
            }
            vec![0.0; 20000]
        };
        model.run(&input)?.to_vec()
    };
    println!(
        "{}",
        serde_json::json!({"model":get("--model")?,"output":output,"info":model.info(),"synthetic":args.contains_key("--synthetic")})
    );
    Ok(())
}
fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
