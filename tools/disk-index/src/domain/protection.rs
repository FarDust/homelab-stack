//! What never counts as space that can be freed.
//!
//! The same rules as `node_retention.domain.protection`. Both are tested with `tools/shared/protection_cases.json`; change
//! the cases together with either side. As decided in docs/adr/disk_index_adr.md, "Protected data".

use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

/// Media library, Docker data (volumes included), game server data (under /var/lib) and system trees.
const PROTECTED_ROOTS: [&str; 14] = [
    "/bin",
    "/boot",
    "/etc",
    "/lib",
    "/lib64",
    "/proc",
    "/sbin",
    "/sys",
    "/usr",
    "/var/lib",
    "/run",
    "/srv/docker",
    "/srv/docker-data",
    "/srv/media",
];

const LARGE: i64 = 10 * 1024 * 1024;
const TINY: i64 = 1024;

/// Model folders of the common tools, below `.cache`.
const CACHE_FOLDERS: [&str; 17] = [
    "huggingface",
    "torch",
    "whisper",
    "faster-whisper",
    "clip",
    "open_clip",
    "vllm",
    "llama.cpp",
    "modelscope",
    "ollama",
    "comfyui",
    "sentence-transformers",
    "sentence_transformers",
    "diffusers",
    "lm-studio",
    "kagglehub",
    "gpt4all",
];
/// The other ones, as consecutive names.
const MODEL_FOLDERS: [&[&str]; 8] = [
    &[".ollama", "models"],
    &[".lmstudio"],
    &[".u2net"],
    &[".insightface"],
    &[".easyocr"],
    &[".keras", "models"],
    &["fastembed_cache"],
    &["speech-models"],
];
const HUB_PREFIX: &[u8] = b"models--";

/// Each pattern has at most one `*`.
const WEIGHTS: [&str; 20] = [
    "*.safetensors",
    "*.sft",
    "*.gguf",
    "*.ggml",
    "*.ckpt",
    "*.pt",
    "*.pt2",
    "*.pth",
    "*.onnx",
    "*.onnx_data",
    "*.tflite",
    "*.keras",
    "*.nemo",
    "*.llamafile",
    "pytorch_model*.bin",
    "adapter_model*.bin",
    "diffusion_pytorch_model*.bin",
    "pytorch_lora_weights*.bin",
    "learned_embeds*.bin",
    "ggml-*.bin",
];
const WEIGHTS_WHEN_LARGE: [&str; 7] = [
    "*.bin",
    "*.h5",
    "*.hdf5",
    "*.pb",
    "*.pkl",
    "*.npz",
    "*.msgpack",
];
const WORLDS_AND_SAVES: [&str; 5] = ["level.dat", "*.mca", "*.ess", "sav.dat", "*.sav"];
/// Packages ship small weights and `.pth` path files that the next install brings back.
const PACKAGE_FOLDERS: [&str; 11] = [
    "uv",
    "uv-cache",
    ".npm",
    "npm-cache",
    "_cacache",
    "go",
    "go-build",
    "site-packages",
    "node_modules",
    ".venv",
    "pip",
];

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum ProtectionRule {
    /// Media library, Docker data, game servers or a system tree.
    ProtectedRoot = 1,
    /// The model folder of a common tool.
    ModelFolder = 2,
    ModelWeights = 3,
    WorldOrSave = 4,
}

impl ProtectionRule {
    pub fn from_code(code: i64) -> Option<Self> {
        [
            Self::ProtectedRoot,
            Self::ModelFolder,
            Self::ModelWeights,
            Self::WorldOrSave,
        ]
        .into_iter()
        .find(|rule| *rule as i64 == code)
    }
}

/// Why a tree is kept, and the root, folder or file that decides it.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Protected {
    pub rule: ProtectionRule,
    pub path: Box<[u8]>,
}

/// What a file name and size say before the folders above are known. Those can get another name without a change in the
/// directory of the file, so the hint is stored and the decision is made with the current path.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Hint {
    WorldOrSave = 1,
    Weights = 2,
    /// Weights, unless a package brought them.
    SmallWeights = 3,
    /// Named like a content hash: weights in a folder `blobs`.
    LargeBlob = 4,
    /// Any other large file: weights in the model folders of ComfyUI.
    LargeFile = 5,
}

impl Hint {
    pub fn from_code(code: i64) -> Option<Self> {
        [
            Self::WorldOrSave,
            Self::Weights,
            Self::SmallWeights,
            Self::LargeBlob,
            Self::LargeFile,
        ]
        .into_iter()
        .find(|hint| *hint as i64 == code)
    }

    /// The rule that keeps a file with this hint in `folder`.
    pub fn decide(self, folder: &[u8]) -> Option<ProtectionRule> {
        let lower = folder.to_ascii_lowercase();
        let folders: Vec<&[u8]> = lower.split(|byte| *byte == b'/').collect();
        let in_comfyui = || {
            folders
                .windows(2)
                .any(|pair| pair[0].starts_with(b"comfyui") && pair[1] == b"models")
        };
        let kept = match self {
            Self::WorldOrSave => return Some(ProtectionRule::WorldOrSave),
            Self::Weights => true,
            Self::SmallWeights => !folders.iter().any(|name| {
                PACKAGE_FOLDERS
                    .iter()
                    .any(|known| known.as_bytes() == *name)
            }),
            Self::LargeBlob => folders.last() == Some(&&b"blobs"[..]) || in_comfyui(),
            Self::LargeFile => in_comfyui(),
        };
        kept.then_some(ProtectionRule::ModelWeights)
    }
}

fn matches(name: &[u8], pattern: &str) -> bool {
    match pattern.split_once('*') {
        None => name == pattern.as_bytes(),
        Some((start, end)) => {
            name.len() >= start.len() + end.len()
                && name.starts_with(start.as_bytes())
                && name.ends_with(end.as_bytes())
        }
    }
}

fn is_content_hash(name: &[u8]) -> bool {
    let digits = name.strip_prefix(b"sha256-").unwrap_or(name);
    (40..=64).contains(&digits.len())
        && digits
            .iter()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// What the name and size of a regular file say.
pub fn hint(name: &[u8], size: i64) -> Option<Hint> {
    let name = name.to_ascii_lowercase();
    let any = |patterns: &[&str]| patterns.iter().any(|pattern| matches(&name, pattern));
    let large = size >= LARGE;
    if any(&WORLDS_AND_SAVES) {
        return Some(Hint::WorldOrSave);
    }
    if any(&WEIGHTS) {
        if large {
            return Some(Hint::Weights);
        }
        let path_file = (name.ends_with(b".pt") || name.ends_with(b".pth")) && size < TINY;
        return (!path_file).then_some(Hint::SmallWeights);
    }
    if !large {
        None
    } else if any(&WEIGHTS_WHEN_LARGE) {
        Some(Hint::Weights)
    } else if is_content_hash(&name) {
        Some(Hint::LargeBlob)
    } else {
        Some(Hint::LargeFile)
    }
}

/// Why this regular file keeps every tree that holds it.
pub fn protected_file(folder: &[u8], name: &[u8], size: i64) -> Option<ProtectionRule> {
    hint(name, size)?.decide(folder)
}

fn is_within(path: &[u8], other: &[u8]) -> bool {
    super::paths::relative(other, path).is_some()
}

/// The model folder that `path` is or lies in. Upper and lower case count as the same.
fn model_folder(path: &[u8]) -> Option<&[u8]> {
    let lower = path.to_ascii_lowercase();
    let mut names: Vec<(&[u8], usize)> = Vec::new();
    let mut end = 0;
    for name in lower.split(|byte| *byte == b'/') {
        end += name.len();
        names.push((name, end));
        end += 1;
    }
    let is = |place: usize, name: &str| names.get(place).is_some_and(|n| n.0 == name.as_bytes());
    for (start, (name, end)) in names.iter().enumerate() {
        if *name == b".cache" && CACHE_FOLDERS.iter().any(|folder| is(start + 1, folder)) {
            return Some(&path[..names[start + 1].1]);
        }
        for folder in MODEL_FOLDERS {
            let found = folder
                .iter()
                .enumerate()
                .all(|(offset, part)| is(start + offset, part));
            if found {
                return Some(&path[..names[start + folder.len() - 1].1]);
            }
        }
        if name.starts_with(HUB_PREFIX) && name.len() > HUB_PREFIX.len() {
            return Some(&path[..*end]);
        }
    }
    None
}

/// What the path of a directory alone decides: it is, lies in or contains a protected root, or it belongs to a model
/// folder.
pub fn protected_path(path: &[u8]) -> Option<Protected> {
    let root = PROTECTED_ROOTS
        .iter()
        .map(|root| root.as_bytes())
        .find(|root| is_within(path, root) || is_within(root, path));
    if let Some(root) = root {
        return Some(Protected {
            rule: ProtectionRule::ProtectedRoot,
            path: root.into(),
        });
    }
    model_folder(path).map(|folder| Protected {
        rule: ProtectionRule::ModelFolder,
        path: folder.into(),
    })
}
