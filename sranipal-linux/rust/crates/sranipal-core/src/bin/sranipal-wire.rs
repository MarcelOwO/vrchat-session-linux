//! Offline raw-byte replay. This command only accepts a regular input file.
use sha2::{Digest, Sha256};
use sranipal_core::wire::{Framer, Mode, MAX_MESSAGE};
use std::{collections::BTreeMap, io::Read};
fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = BTreeMap::new();
    let mut it = std::env::args().skip(1);
    while let Some(key) = it.next() {
        if key == "--help" {
            println!("sranipal-wire --profile service|total|excludes-prefix|platform --input FILE [--channel 0..11] [--chunk-size 1..1048576] [--details on|off]");
            return Ok(());
        }
        if ![
            "--profile",
            "--input",
            "--channel",
            "--chunk-size",
            "--details",
        ]
        .contains(&key.as_str())
        {
            return Err(format!("unknown option: {key}").into());
        }
        let value = it.next().ok_or("missing option value")?;
        if args.insert(key, value).is_some() {
            return Err("duplicate option".into());
        }
    }
    let get = |k: &str| {
        args.get(k)
            .map(String::as_str)
            .ok_or_else(|| format!("missing {k}"))
    };
    let profile = get("--profile")?;
    let mode = match profile {
        "service" => Mode::Service,
        "total" => Mode::Total,
        "excludes-prefix" => Mode::ExcludesPrefix,
        "platform" => Mode::Platform(get("--channel")?.parse()?),
        _ => return Err("unknown profile".into()),
    };
    if profile != "platform" && args.contains_key("--channel") {
        return Err("channel is only supported for platform profile".into());
    }
    let chunk_size = args
        .get("--chunk-size")
        .map(|s| s.parse::<usize>())
        .transpose()?
        .unwrap_or(16384);
    if !(1..=MAX_MESSAGE).contains(&chunk_size) {
        return Err("invalid chunk size".into());
    }
    let details = match args.get("--details").map(String::as_str).unwrap_or("off") {
        "on" => true,
        "off" => false,
        _ => return Err("details must be on or off".into()),
    };
    let path = get("--input")?;
    if !std::fs::metadata(path)?.is_file() {
        return Err("offline replay requires a regular file".into());
    }
    let mut file = std::fs::File::open(path)?;
    if !file.metadata()?.is_file() {
        return Err("offline replay requires a regular file".into());
    }
    let mut framer = Framer::new(mode).map_err(|e| format!("invalid profile: {e:?}"))?;
    let mut input = vec![0u8; chunk_size];
    let mut stream_digest = Sha256::new();
    let mut message_digest = Sha256::new();
    let (mut reads, mut bytes, mut messages, mut payload_bytes, mut max_buffered) =
        (0u64, 0u64, 0u64, 0u64, 0usize);
    loop {
        let n = file.read(&mut input)?;
        if n == 0 {
            break;
        }
        reads += 1;
        bytes += n as u64;
        stream_digest.update(&input[..n]);
        for packet in framer
            .feed(&input[..n])
            .map_err(|e| format!("invalid stream: {e:?}"))?
        {
            messages += 1;
            payload_bytes += packet.message.payload.len() as u64;
            // Canonical decoded representation also includes the completing
            // envelope's channel mask, so chunk-size-sensitive delivery is visible.
            message_digest.update(packet.direction.to_le_bytes());
            for word in packet.message.words {
                message_digest.update(word.to_le_bytes());
            }
            message_digest.update((packet.message.payload.len() as u32).to_le_bytes());
            message_digest.update(&packet.message.payload);
            if details {
                println!(
                    "{}",
                    serde_json::json!({"record":"message","direction":packet.direction,"words":packet.message.words,
                "payload_bytes":packet.message.payload.len(),"payload_sha256":format!("{:x}",Sha256::digest(&packet.message.payload))})
                );
            }
        }
        max_buffered = max_buffered.max(framer.buffered());
    }
    framer
        .finish()
        .map_err(|e| format!("incomplete stream: {e:?}"))?;
    println!(
        "{}",
        serde_json::json!({"record":"summary","profile":profile,"reads":reads,"input_bytes":bytes,"messages":messages,
        "payload_bytes":payload_bytes,"max_buffered_bytes":max_buffered,"input_sha256":format!("{:x}",stream_digest.finalize()),
        "messages_sha256":format!("{:x}",message_digest.finalize()),"device_operations":0})
    );
    Ok(())
}
fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
