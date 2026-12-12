/* RAW 디코더 워커 — LibRaw(WASM)로 카메라 RAW을 실제 현상(디모자이크)합니다.
 * 일반 JPG/PNG/WebP만 쓰는 방문자는 이 파일도, libraw.wasm(약 0.8MB)도 내려받지 않습니다.
 * RAW 파일을 실제로 열 때 한 번만 불러옵니다.
 *
 * LibRaw: LGPL-2.1 / CDDL — https://www.libraw.org/
 * libraw-wasm(WASM 빌드·JS 바인딩): MIT, https://github.com/colorhythm/libraw-wasm
 * 자세한 고지는 ./vendor/NOTICE-libraw.txt 참고.
 */
import LibRawModule from './vendor/libraw.js';

let modPromise = null;

async function getModule() {
  if (!modPromise) {
    const base = new URL('./vendor/', import.meta.url);
    modPromise = LibRawModule({
      locateFile: (path) => new URL(path, base).href,
      print: () => {},
      printErr: () => {},
    });
  }
  return modPromise;
}

function strErr(mod, lr, code) {
  let msg = '';
  try {
    const ptr = mod._libraw_strerror(code);
    if (ptr) {
      const heap = mod.HEAPU8;
      let s = '';
      for (let i = ptr; heap[i] && i < ptr + 400; i++) s += String.fromCharCode(heap[i]);
      msg = s;
    }
  } catch (e) { /* ignore */ }
  return msg || ('LibRaw 오류 코드 ' + code);
}

/** LibRaw 처리 결과(struct libraw_processed_image_t)를 RGBA 바이트로 푼다. */
function toRgba(mod, memImg) {
  const heap = mod.HEAPU8;
  const dv = new DataView(heap.buffer);
  const width = dv.getUint16(memImg + 6, true);
  const height = dv.getUint16(memImg + 4, true);
  const colors = dv.getUint16(memImg + 8, true);
  const bits = dv.getUint16(memImg + 10, true);
  const dataSize = dv.getUint32(memImg + 12, true);
  const dataPtr = memImg + 16;
  const px = width * height;

  if (!width || !height) throw new Error('현상 결과 크기를 읽지 못했습니다');
  if (dataSize < px * colors * (bits / 8)) throw new Error('현상 결과 데이터가 잘렸습니다');

  const out = new Uint8ClampedArray(px * 4);

  if (bits === 8) {
    if (colors === 3) {
      for (let i = 0, s = dataPtr, o = 0; i < px; i++, s += 3, o += 4) {
        out[o] = heap[s]; out[o + 1] = heap[s + 1]; out[o + 2] = heap[s + 2]; out[o + 3] = 255;
      }
    } else if (colors === 4) {
      for (let i = 0, s = dataPtr, o = 0; i < px; i++, s += 4, o += 4) {
        out[o] = heap[s]; out[o + 1] = heap[s + 1]; out[o + 2] = heap[s + 2]; out[o + 3] = 255;
      }
    } else {
      for (let i = 0, s = dataPtr, o = 0; i < px; i++, s += colors, o += 4) {
        const g = heap[s];
        out[o] = g; out[o + 1] = g; out[o + 2] = g; out[o + 3] = 255;
      }
    }
  } else if (bits === 16) {
    if (colors >= 3) {
      for (let i = 0, s = dataPtr, o = 0; i < px; i++, s += colors * 2, o += 4) {
        out[o] = dv.getUint16(s, true) >> 8;
        out[o + 1] = dv.getUint16(s + 2, true) >> 8;
        out[o + 2] = dv.getUint16(s + 4, true) >> 8;
        out[o + 3] = 255;
      }
    } else {
      for (let i = 0, s = dataPtr, o = 0; i < px; i++, s += 2, o += 4) {
        const g = dv.getUint16(s, true) >> 8;
        out[o] = g; out[o + 1] = g; out[o + 2] = g; out[o + 3] = 255;
      }
    }
  } else {
    throw new Error('지원하지 않는 픽셀 형식(' + bits + 'bit)입니다');
  }
  return { width, height, rgba: out };
}

function decode(mod, bytes, opts) {
  const stage = opts && opts.stage ? opts.stage : () => {};
  const lr = mod._libraw_init(0);
  if (!lr) throw new Error('LibRaw 초기화에 실패했습니다');
  let filePtr = 0;
  let memImg = 0;
  try {
    // sRGB 8bit 출력, 카메라 화이트밸런스, AHD 디모자이크 (dcraw 기본값과 동일한 계열)
    mod._libraw_set_output_bps(lr, 8);
    mod._libraw_set_output_color(lr, 1);
    mod._libraw_set_use_camera_wb(lr, 1);
    mod._libraw_set_demosaic(lr, 3);
    mod._libraw_set_no_auto_bright(lr, 0);

    filePtr = mod._malloc(bytes.byteLength);
    if (!filePtr) throw makeErr('MEM', '메모리가 부족해 RAW 파일을 올리지 못했습니다');
    mod.HEAPU8.set(bytes, filePtr);

    stage('read');
    let rc = mod._libraw_open_buffer(lr, filePtr, bytes.byteLength);
    if (rc) throw makeErr('FORMAT', strErr(mod, lr, rc));

    rc = mod._libraw_unpack(lr);
    if (rc) throw makeErr('DECODE', strErr(mod, lr, rc));
    mod._free(filePtr); filePtr = 0;

    // 초대형 RAW: 4천만 화소 이상이면 절반 해상도로 현상해 브라우저 메모리·시간을 지킨다.
    let halfSized = false;
    const iw = mod._libraw_get_iwidth(lr);
    const ih = mod._libraw_get_iheight(lr);
    if (iw && ih && iw * ih >= 40e6) {
      mod._libraw_set_half_size(lr, 1);
      halfSized = true;
    }

    stage('process');
    rc = mod._libraw_dcraw_process(lr);
    if (rc) throw makeErr('PROCESS', strErr(mod, lr, rc));

    const errcPtr = mod._malloc(4);
    mod.HEAPU8[errcPtr] = 0;
    memImg = mod._libraw_dcraw_make_mem_image(lr, errcPtr);
    const code = new DataView(mod.HEAPU8.buffer).getInt32(errcPtr, true);
    mod._free(errcPtr);
    if (!memImg) throw makeErr(code === -100007 ? 'MEM' : 'PROCESS', strErr(mod, lr, code));

    stage('convert');
    const res = toRgba(mod, memImg);
    res.halfSized = halfSized;
    return res;
  } finally {
    if (filePtr) mod._free(filePtr);
    if (memImg) mod._libraw_dcraw_clear_mem(memImg);
    try { mod._libraw_recycle(lr); } catch (e) { /* ignore */ }
    try { mod._libraw_close(lr); } catch (e) { /* ignore */ }
  }
}

function makeErr(kind, message) {
  const e = new Error(message);
  e.kind = kind;
  return e;
}

self.onmessage = async (ev) => {
  const { id, buffer } = ev.data || {};
  if (!id) return;
  const stage = (name) => self.postMessage({ id, stage: name });
  try {
    stage('init');
    const mod = await getModule();
    stage('open');
    const res = decode(mod, new Uint8Array(buffer), { stage });
    self.postMessage(
      { id, ok: true, width: res.width, height: res.height, halfSized: res.halfSized, rgba: res.rgba },
      [res.rgba.buffer]
    );
  } catch (err) {
    self.postMessage({
      id,
      ok: false,
      kind: (err && err.kind) || 'UNKNOWN',
      message: (err && err.message) || String(err),
    });
  }
};
