"""Install the optional Haas-ja v1.5 Japanese ASR (4-bit) as ONNX.

Downloads the 4-bit weights of StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit
(Apache-2.0, pinned revision, SHA-256 checked) and converts them losslessly to an
ONNX encoder (com.microsoft MatMulNBits, 4-bit) plus numpy decoder weights.
The `onnx` package is used only in a temporary environment; neither it nor
PyTorch is installed into the application's runtime environment.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import urllib.request
import venv
from pathlib import Path

REPO = "StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit"
REVISION = "fcf26b08e09086a101995644c6d29cfc28cf9563"
WEIGHTS = "output/haas-ja-q4.safetensors"
WEIGHTS_SIZE = 338528822
WEIGHTS_SHA256 = "559901173f1b651fea2d6c776d3eef2b1b69a857b7a31cb7043a38c05c62443f"
LEGAL_FILES = ("LICENSE", "NOTICE")
CONVERSION_VERSION = 1
LAYERS = 24
MATRICES = (
    "feed_forward1.linear1", "feed_forward1.linear2",
    "self_attn.linear_q", "self_attn.linear_k", "self_attn.linear_v",
    "self_attn.linear_out", "self_attn.linear_pos",
    "conv.pointwise_conv1", "conv.pointwise_conv2",
    "feed_forward2.linear1", "feed_forward2.linear2",
)


def _url(name):
    return f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}"


def download(name, dest, size=None, sha256=None):
    print(f"ダウンロード中: {name}")
    part = Path(str(dest) + ".part")
    digest = hashlib.sha256()
    with urllib.request.urlopen(_url(name), timeout=60) as response, part.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if size is not None and part.stat().st_size != size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{name} のサイズが一致しません")
    if sha256 is not None and digest.hexdigest() != sha256:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{name} のSHA-256が一致しません")
    part.replace(dest)


# ------------------------------------------------------------------ conversion
# Everything below runs in the temporary environment (numpy + onnx only).

def read_safetensors(path):
    """Minimal reader that also handles BF16, which numpy lacks."""
    import numpy as np
    raw = Path(path).read_bytes()
    n = int.from_bytes(raw[:8], "little")
    header = json.loads(raw[8:8 + n])
    meta = header.pop("__metadata__", {})
    types = {"F32": np.float32, "F16": np.float16, "I8": np.int8, "U8": np.uint8,
             "BF16": np.uint16}
    tensors = {}
    for key, info in header.items():
        dtype = np.dtype(types[info["dtype"]])
        a, b = info["data_offsets"]
        arr = np.frombuffer(raw, dtype=dtype, count=(b - a) // dtype.itemsize, offset=8 + n + a)
        if info["dtype"] == "BF16":
            arr = (arr.astype(np.uint32) << 16).view(np.float32)
        tensors[key] = arr.reshape(info["shape"])
    return tensors, meta


def expand_codes(code, kind, size):
    import numpy as np
    if kind == "int8":
        return code.view(np.int8)
    if kind == "q4":
        return (np.stack((code & 15, code >> 4), 1).reshape(-1).astype(np.int8) - 8)[:size]
    if kind == "ternary":
        digits = np.arange(256, dtype=np.int32)[:, None]
        lut = ((digits // np.array([1, 3, 9, 27, 81])) % 3 - 1).astype(np.int8)
        return lut[code.astype(np.int32)].reshape(-1)[:size]
    raise ValueError(f"未対応の量子化形式: {kind}")


def build_model(weights_path, out_dir):
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    tensors, meta = read_safetensors(weights_path)
    if meta.get("format") != "haas-ja-redux-v1":
        raise ValueError("Haas-ja Redux形式ではありません")
    specs = json.loads(meta["spec"])
    plain, quant = {}, {}
    for key, item in tensors.items():
        if key.endswith("_scale") or key == "vocab":
            continue
        if key in specs:
            kind, width, shape = specs[key]
            scale = tensors[key + "_scale"]
            code = expand_codes(item, kind, scale.size * width).reshape(-1, width)
            quant[key] = (code, scale, kind, width, shape)
        else:
            plain[key] = item.astype(np.float32)

    def dequant(key):
        code, scale, _, _, shape = quant[key]
        return (code.astype(np.float32) * scale.astype(np.float32)[:, None]).reshape(shape)

    nodes, inits, counter = [], [], [0]

    def name(prefix):
        counter[0] += 1
        return f"{prefix}_{counter[0]}"

    def const(arr, prefix="c"):
        n = name(prefix)
        inits.append(numpy_helper.from_array(np.asarray(arr), n))
        return n

    def op(op_type, inputs, n_out=1, domain=None, **attrs):
        outs = [name(op_type.lower()) for _ in range(n_out)]
        nodes.append(helper.make_node(op_type, inputs, outs, domain=domain, **attrs))
        return outs[0] if n_out == 1 else outs

    def i64(values):
        return const(np.array(values, dtype=np.int64), "i64")

    def f32(value):
        return const(np.array(value, dtype=np.float32), "f32")

    def nbits(x, key):
        """x @ W^T with W kept as 4-bit codes (zero point 8) and FP16 block scales."""
        code, scale, kind, width, shape = quant[key]
        if kind not in ("q4", "ternary"):
            raise ValueError(f"{key}: 4bit化できない形式 {kind}")
        n, k = shape[0], int(np.prod(shape[1:]))
        blocks = k // width
        u = (code.reshape(n, blocks, width).astype(np.int16) + 8).astype(np.uint8)
        packed = (u[..., 0::2] | (u[..., 1::2] << 4)).astype(np.uint8)
        s = op("Cast", [const(scale.reshape(-1).astype(np.float16))], to=TensorProto.FLOAT)
        return op("MatMulNBits", [x, const(packed), s], domain="com.microsoft",
                  K=k, N=n, bits=4, block_size=width)

    def dense(x, w, bias=None):
        y = op("MatMul", [x, const(np.ascontiguousarray(w.T.astype(np.float32)))])
        return op("Add", [y, const(bias)]) if bias is not None else y

    def layernorm(x, p, prefix):
        return op("LayerNormalization", [x, const(p[prefix + ".weight"]), const(p[prefix + ".bias"])],
                  axis=-1, epsilon=1e-5)

    def silu(x):
        return op("Mul", [x, op("Sigmoid", [x])])

    def heads(t):
        return op("Transpose", [op("Reshape", [t, i64([0, 0, 8, 128])])], perm=[0, 2, 1, 3])

    # Subsampling (x8) and input projection.
    x = "features"
    for j in (0, 2, 3, 5, 6):
        p = f"encoder.pre_encode.conv.{j}"
        down = j in (0, 2, 5)
        x = op("Conv", [x, const(plain[p + ".weight"]), const(plain[p + ".bias"])],
               strides=[2, 2] if down else [1, 1], pads=[int(down)] * 4,
               group=256 if j in (2, 5) else 1)
        if j in (0, 3, 6):
            x = op("Relu", [x])
    x = op("Reshape", [op("Transpose", [x], perm=[0, 2, 1, 3]), i64([0, 0, 4096])])
    x = dense(x, dequant("encoder.pre_encode.out.weight"), plain["encoder.pre_encode.out.bias"])
    x = op("Mul", [x, f32(32.0)])

    shape = op("Shape", [x])
    batch = op("Slice", [shape, i64([0]), i64([1])])
    steps = op("Slice", [shape, i64([1]), i64([2])])
    steps2 = op("Mul", [steps, i64([2])])
    shift1 = op("Concat", [batch, i64([8]), steps2, steps], axis=0)
    shift2 = op("Concat", [batch, i64([8]), steps, op("Sub", [steps2, i64([1])])], axis=0)
    drops = [op("Unsqueeze", [op("Gather", ["conv_drop", i64(o - 1)], axis=0), i64([0, 1])])
             for o in range(1, 5)]

    for i in range(LAYERS):
        prefix = f"encoder.layers.{i}."
        p = {k[len(prefix):]: v for k, v in plain.items() if k.startswith(prefix)}

        def lin(t, m):
            return nbits(t, prefix + m + ".weight")

        def ff(t, num):
            h = silu(lin(layernorm(t, p, "norm_feed_forward" + num), f"feed_forward{num}.linear1"))
            return op("Add", [t, op("Mul", [lin(h, f"feed_forward{num}.linear2"), f32(0.5)])])

        x = ff(x, "1")
        h = layernorm(x, p, "norm_self_att")
        q, k, v = (heads(lin(h, "self_attn.linear_" + c)) for c in "qkv")
        u = op("Add", [q, const(p["self_attn.pos_bias_u"][:, None, :])])
        r = op("Add", [q, const(p["self_attn.pos_bias_v"][:, None, :])])
        pos = op("Transpose", [op("Reshape", [lin("pos", "self_attn.linear_pos"),
                                              i64([1, -1, 8, 128])])], perm=[0, 2, 3, 1])
        bd = op("Pad", [op("MatMul", [r, pos]), i64([0, 0, 0, 1, 0, 0, 0, 0])])
        bd = op("Slice", [op("Reshape", [bd, shift1]), i64([1]), i64([2 ** 62]), i64([2])])
        bd = op("Slice", [op("Reshape", [bd, shift2]), i64([0]), steps, i64([3])])
        ac = op("MatMul", [u, op("Transpose", [k], perm=[0, 1, 3, 2])])
        scores = op("Mul", [op("Add", [ac, bd]), f32(128 ** -0.5)])
        scores = op("Where", ["attn_mask", f32(-np.inf), scores])
        att = op("MatMul", [op("Softmax", [scores], axis=-1), v])
        att = op("Reshape", [op("Transpose", [att], perm=[0, 2, 1, 3]), i64([0, 0, 1024])])
        x = op("Add", [x, lin(att, "self_attn.linear_out")])

        h = lin(layernorm(x, p, "norm_conv"), "conv.pointwise_conv1")
        a, b = op("Split", [h, i64([1024, 1024])], n_out=2, axis=-1)
        h = op("Where", ["pad", f32(0.0), op("Mul", [a, op("Sigmoid", [b])])])
        ht = op("Transpose", [h], perm=[0, 2, 1])
        dw = p["conv.depthwise_conv.weight"]
        co = op("Conv", [ht, const(dw)], pads=[4, 4], group=1024)
        padded = op("Pad", [ht, i64([0, 0, 0, 0, 0, 4])])
        for o in range(1, 5):  # streaming right-edge correction (zero when conv_drop is 0)
            shifted = op("Slice", [padded, i64([o]), op("Add", [steps, i64([o])]), i64([2])])
            co = op("Sub", [co, op("Mul", [op("Mul", [shifted, const(dw[None, :, 0, 4 + o, None])]),
                                           drops[o - 1]])])
        bn_scale = p["conv.batch_norm.weight"] / np.sqrt(p["conv.batch_norm.running_var"] + 1e-5)
        bn_shift = p["conv.batch_norm.bias"] - p["conv.batch_norm.running_mean"] * bn_scale
        h = op("Add", [op("Mul", [co, const(bn_scale[None, :, None])]), const(bn_shift[None, :, None])])
        x = op("Add", [x, lin(silu(op("Transpose", [h], perm=[0, 2, 1])), "conv.pointwise_conv2")])
        x = layernorm(ff(x, "2"), p, "norm_out")

    out = dense(x, plain["joint.enc.weight"], plain["joint.enc.bias"])
    nodes.append(helper.make_node("Identity", [out], ["enc"]))
    graph = helper.make_graph(nodes, "haas_ja_encoder", [
        helper.make_tensor_value_info("features", TensorProto.FLOAT, ["B", 1, "Tm", 128]),
        helper.make_tensor_value_info("pos", TensorProto.FLOAT, ["P", 1024]),
        helper.make_tensor_value_info("attn_mask", TensorProto.BOOL, ["B", 1, "T", "T"]),
        helper.make_tensor_value_info("pad", TensorProto.BOOL, ["B", "T", 1]),
        helper.make_tensor_value_info("conv_drop", TensorProto.FLOAT, [4, "T"]),
    ], [helper.make_tensor_value_info("enc", TensorProto.FLOAT, ["B", "T", 640])], inits)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17),
                                                    helper.make_opsetid("com.microsoft", 1)])
    model.ir_version = 9
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    onnx.save(model, str(out_dir / "haas_encoder.onnx"))

    decoder = {k: v for k, v in plain.items()
               if k.startswith(("decoder.", "joint.", "preprocessor.", "mode_tags."))}
    for key in ("decoder.prediction.embed.weight", "joint.joint_net.2.weight"):
        decoder[key] = dequant(key)
    np.savez(out_dir / "haas_decoder.npz", **decoder)
    (out_dir / "tokenizer.model").write_bytes(tensors["vocab"].tobytes())


def convert_in_temporary_environment(weights, converted):
    with tempfile.TemporaryDirectory(prefix="gijiroku-haas-") as folder:
        environment = Path(folder) / "venv"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        subprocess.check_call([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                               "numpy>=2", "onnx>=1.17"])
        subprocess.check_call([str(python), str(Path(__file__).resolve()),
                               "--_convert", str(weights), str(converted)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="導入済みでも再変換する")
    parser.add_argument("--_convert", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args._convert is not None:
        build_model(*args._convert)
        return

    from gijiroku.asr.haas import HAAS_FILES, haas_model_dir, HaasJapaneseASR
    from gijiroku.network import apply_saved_network_settings
    from gijiroku.paths import MODELS_DIR

    apply_saved_network_settings()

    destination = Path(haas_model_dir(MODELS_DIR))
    manifest = destination / "installation.json"
    if not args.force and manifest.is_file() and all((destination / n).is_file() for n in HAAS_FILES):
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if (info.get("revision"), info.get("conversion_version")) == (REVISION, CONVERSION_VERSION):
            print(f"Haas日本語モデル導入済み: {destination}")
            return

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".haas-staging-") as staging:
        staging = Path(staging)
        weights = staging / "haas-ja-q4.safetensors"
        download(WEIGHTS, weights, WEIGHTS_SIZE, WEIGHTS_SHA256)
        converted = staging / "converted"
        print("ONNXへ変換中（一時環境: numpy + onnx）...")
        convert_in_temporary_environment(weights, converted)
        for name in LEGAL_FILES:
            download(name, converted / name)
        (converted / "installation.json").write_text(json.dumps({
            "repository": REPO, "revision": REVISION, "weights": WEIGHTS,
            "weights_sha256": WEIGHTS_SHA256, "format": "onnx-matmulnbits-4bit",
            "conversion_version": CONVERSION_VERSION, "license": "Apache-2.0",
        }, indent=2), encoding="utf-8")

        print("変換結果を検証中...")
        import numpy as np
        model = HaasJapaneseASR(str(converted), threads=2)
        if not isinstance(model.transcribe(np.zeros(16000, dtype=np.float32)), str):
            raise RuntimeError("Haasモデルの検証に失敗しました。既存モデルは更新しません")
        del model
        weights.unlink()
        backup = None
        if destination.exists():
            backup = staging / "previous"
            destination.replace(backup)
        try:
            converted.replace(destination)
        except OSError:
            if backup is not None and backup.exists() and not destination.exists():
                backup.replace(destination)
            raise
    print(f"完了: {destination}（Apache-2.0。LICENSE / NOTICE 同梱）")


if __name__ == "__main__":
    main()
