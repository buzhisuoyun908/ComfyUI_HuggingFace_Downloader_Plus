export function toMirrorUrl(value) {
    return String(value || "").replace(/^(https?:\/\/)huggingface\.co(?=[:/?#]|$)/i, "$1hf-mirror.com");
}

export function toMainUrl(value) {
    return String(value || "").replace(/^(https?:\/\/)hf-mirror\.com(?=[:/?#]|$)/i, "$1huggingface.co");
}
