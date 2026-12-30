// One recording per process. TinyASR's file API takes mono 16 kHz float PCM in chunks.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { openSync, readFileSync } from 'node:fs';

const asset = name => readFileSync(new URL(name, import.meta.url));
const { instance } = await WebAssembly.instantiate(asset('tinyasr.wasm'), {
    env: { now: () => performance.now() / 1000 },
});
const asr = instance.exports;

function put(bytes) {
    const ptr = asr.tinyasr_alloc(bytes.length);
    Buffer.from(asr.memory.buffer).set(bytes, ptr);
    return [ptr, bytes.length];
}

function string(ptr) {
    const memory = Buffer.from(asr.memory.buffer);
    return memory.toString('utf8', ptr, memory.indexOf(0, ptr));
}

const error = asr.tinyasr_alloc(256);
const model = put(asset('pl-cs-sk.tzf'));
const vad = put(asset('silero_vad.onnx'));
const models = asr.tinyasr_load(...model, ...vad, error, 256);
if (!models) throw new Error(string(error));
asr.tinyasr_dealloc(...model);
asr.tinyasr_dealloc(...vad);
const [language] = put(Buffer.from('cs\0'));
const file = asr.tinyasr_file_new(models, language, 4, error, 256);
if (!file) throw new Error(string(error));

const words = [];
function drain() {
    for (let ptr; (ptr = asr.tinyasr_file_next(file));) {
        // Reset Hermes's idle timeout on long recordings. It includes both streams in errors,
        // so don't disclose a partial transcript if decoding later fails.
        process.stderr.write('.');
        for (const word of JSON.parse(string(ptr))) words.push(word.text);
    }
}

// Only the open recording, never a URL or a file referenced from a playlist.
const decoder = spawn('/usr/bin/ffmpeg', [
    '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'fd', '-i', 'fd:',
    '-vn', '-ac', '1', '-ar', '16000', '-f', 'f32le', 'pipe:1',
], { stdio: [openSync(process.argv[2], 'r'), 'pipe', 'inherit'] });
const done = once(decoder, 'close');
let tail = Buffer.alloc(0);
for await (const chunk of decoder.stdout) {
    const bytes = tail.length ? Buffer.concat([tail, chunk]) : chunk;
    const [ptr, length] = put(bytes);
    asr.tinyasr_file_push(file, ptr, Math.floor(length / 4));
    asr.tinyasr_dealloc(ptr, length);
    drain();
    tail = bytes.subarray(length - length % 4);
}
const [status] = await done;
if (status !== 0 || tail.length) throw new Error('Audio decoding failed');
asr.tinyasr_file_finish(file);
drain();
console.log(words.join(' '));
