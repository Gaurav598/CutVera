"""OpenCV Zoo YuNet (2023mar) ONNX Runtime CPU face detector & PyAV frame sampler.

Provenance:
- Repository: opencv/opencv_zoo
- Pinned commit: 48b10fa505aeb51fbd127fc60a5c660040e823b7
- Artifact: models/face_detection_yunet/face_detection_yunet_2023mar.onnx
- Size: 232,589 bytes
- SHA-256: 8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4
- License: MIT (Copyright (c) 2020 Shiqi Yu <shiqi.yu@gmail.com>)

Zero OpenCV, zero PyTorch, zero biometric identification, zero active-speaker claims.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from app.services.resources import OperationCancelledError

YUNET_MODEL_NAME = "face_detection_yunet_2023mar.onnx"
YUNET_REPO = "opencv/opencv_zoo"
YUNET_COMMIT = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
YUNET_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
YUNET_SIZE_BYTES = 232_589
YUNET_LICENSE = "MIT (Copyright (c) 2020 Shiqi Yu)"
YUNET_INPUT_SIZE = 640
YUNET_STRIDES = (8, 16, 32)


class FaceDetectionError(RuntimeError):
    """Raised when YuNet model verification or ONNX inference fails."""


@dataclass(frozen=True)
class FaceDetection:
    timestamp_sec: float
    x: float  # source pixels (left)
    y: float  # source pixels (top)
    w: float  # source pixels
    h: float  # source pixels
    x_norm: float  # [0, 1]
    y_norm: float
    w_norm: float
    h_norm: float
    confidence: float
    landmarks: tuple[tuple[float, float], ...]  # 5 points in source pixels (if decoded)
    source_width: int
    source_height: int

    @property
    def cx_norm(self) -> float:
        return self.x_norm + self.w_norm / 2.0

    @property
    def cy_norm(self) -> float:
        return self.y_norm + self.h_norm / 2.0

    @property
    def area_norm(self) -> float:
        return self.w_norm * self.h_norm

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "landmarks": [list(pt) for pt in self.landmarks]}


@dataclass(frozen=True)
class SampledFrameAnalysis:
    frame_count: int
    source_width: int
    source_height: int
    sample_fps: float
    scene_cuts: tuple[float, ...]
    detections: tuple[FaceDetection, ...]
    processing_duration_sec: float


def verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(262_144)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower() == expected_sha256.lower()


def _nms_numpy(boxes_xyxy: np.ndarray, scores: np.ndarray, iou_threshold: float) -> list[int]:
    if boxes_xyxy.shape[0] == 0:
        return []
    order = np.argsort(scores)[::-1]
    keep: list[int] = []
    x1 = boxes_xyxy[:, 0]
    y1 = boxes_xyxy[:, 1]
    x2 = boxes_xyxy[:, 2]
    y2 = boxes_xyxy[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0.0, inter / union, 0.0)
        order = rest[iou <= iou_threshold]
    return keep


def decode_yunet_outputs(
    outputs: list[np.ndarray],
    *,
    timestamp_sec: float,
    src_width: int,
    src_height: int,
    scale: float,
    pad_x: int,
    pad_y: int,
    conf_threshold: float = 0.6,
    nms_threshold: float = 0.3,
    input_size: int = YUNET_INPUT_SIZE,
) -> list[FaceDetection]:
    """Decode YuNet 2023mar 12-tensor output heads into source-mapped FaceDetection boxes."""
    if len(outputs) != 12 or src_width <= 0 or src_height <= 0 or scale <= 0:
        return []

    boxes_list: list[np.ndarray] = []
    scores_list: list[np.ndarray] = []
    kps_list: list[np.ndarray] = []

    for idx, stride in enumerate(YUNET_STRIDES):
        cls_s = np.clip(outputs[idx].reshape(-1), 0.0, 1.0)
        obj_s = np.clip(outputs[idx + 3].reshape(-1), 0.0, 1.0)
        scores = np.sqrt(cls_s * obj_s)
        mask = scores >= conf_threshold
        if not np.any(mask):
            continue

        grid = input_size // stride
        # Generate (col, row) anchors in row-major order matching YuNet head layout.
        cols = np.tile(np.arange(grid, dtype=np.float32), grid)
        rows = np.repeat(np.arange(grid, dtype=np.float32), grid)

        bbox = outputs[idx + 6].reshape(-1, 4)[mask]
        kps = outputs[idx + 9].reshape(-1, 10)[mask]
        c_sel = cols[mask]
        r_sel = rows[mask]

        cx = (c_sel + bbox[:, 0]) * stride
        cy = (r_sel + bbox[:, 1]) * stride
        bw = np.exp(np.clip(bbox[:, 2], -10.0, 10.0)) * stride
        bh = np.exp(np.clip(bbox[:, 3], -10.0, 10.0)) * stride
        x1 = cx - bw * 0.5
        y1 = cy - bh * 0.5
        x2 = cx + bw * 0.5
        y2 = cy + bh * 0.5

        decoded_kps = np.zeros_like(kps)
        for p in range(5):
            decoded_kps[:, 2 * p] = (c_sel + kps[:, 2 * p]) * stride
            decoded_kps[:, 2 * p + 1] = (r_sel + kps[:, 2 * p + 1]) * stride

        boxes_list.append(np.stack([x1, y1, x2, y2], axis=1))
        scores_list.append(scores[mask])
        kps_list.append(decoded_kps)

    if not boxes_list:
        return []

    all_boxes = np.concatenate(boxes_list, axis=0)
    all_scores = np.concatenate(scores_list, axis=0)
    all_kps = np.concatenate(kps_list, axis=0)
    kept = _nms_numpy(all_boxes, all_scores, nms_threshold)

    results: list[FaceDetection] = []
    for k in kept:
        bx1, by1, bx2, by2 = all_boxes[k]
        sx1 = max(0.0, min(float(src_width), (float(bx1) - pad_x) / scale))
        sy1 = max(0.0, min(float(src_height), (float(by1) - pad_y) / scale))
        sx2 = max(sx1, min(float(src_width), (float(bx2) - pad_x) / scale))
        sy2 = max(sy1, min(float(src_height), (float(by2) - pad_y) / scale))
        sw = sx2 - sx1
        sh = sy2 - sy1
        if sw < 2.0 or sh < 2.0:
            continue
        lms: list[tuple[float, float]] = []
        for p in range(5):
            lx = max(0.0, min(float(src_width), (float(all_kps[k, 2 * p]) - pad_x) / scale))
            ly = max(0.0, min(float(src_height), (float(all_kps[k, 2 * p + 1]) - pad_y) / scale))
            lms.append((round(lx, 2), round(ly, 2)))
        results.append(
            FaceDetection(
                timestamp_sec=round(float(timestamp_sec), 4),
                x=round(sx1, 2),
                y=round(sy1, 2),
                w=round(sw, 2),
                h=round(sh, 2),
                x_norm=round(sx1 / src_width, 5),
                y_norm=round(sy1 / src_height, 5),
                w_norm=round(sw / src_width, 5),
                h_norm=round(sh / src_height, 5),
                confidence=round(float(all_scores[k]), 4),
                landmarks=tuple(lms),
                source_width=src_width,
                source_height=src_height,
            )
        )
    return results


class YuNetFaceDetector:
    """CPU-only ONNX Runtime wrapper for YuNet 2023mar with strict SHA-256 verification."""

    def __init__(
        self,
        model_path: Path,
        *,
        expected_sha256: str = YUNET_SHA256,
        verify_checksum: bool = True,
        intra_op_threads: int = 2,
    ) -> None:
        self.model_path = model_path.resolve()
        if not self.model_path.is_file():
            raise FaceDetectionError(f"YuNet model file not found: {self.model_path.name}")
        if verify_checksum and not verify_file_sha256(self.model_path, expected_sha256):
            raise FaceDetectionError("YuNet ONNX SHA-256 checksum verification failed.")

        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(intra_op_threads))
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        self._session = ort.InferenceSession(
            str(self.model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._lock = threading.Lock()

    def detect_bgr_array(
        self,
        bgr_frame: np.ndarray,
        *,
        timestamp_sec: float = 0.0,
        conf_threshold: float = 0.6,
        nms_threshold: float = 0.3,
    ) -> list[FaceDetection]:
        """Detect face-like regions on a `H×W×3` uint8 BGR image (letterboxed to 640×640)."""
        if bgr_frame.ndim != 3 or bgr_frame.shape[2] != 3:
            raise FaceDetectionError("Expected HxWx3 BGR uint8 frame.")
        src_h, src_w = int(bgr_frame.shape[0]), int(bgr_frame.shape[1])
        scale = min(YUNET_INPUT_SIZE / src_w, YUNET_INPUT_SIZE / src_h)
        new_w = max(1, int(round(src_w * scale)))
        new_h = max(1, int(round(src_h * scale)))
        pad_x = (YUNET_INPUT_SIZE - new_w) // 2
        pad_y = (YUNET_INPUT_SIZE - new_h) // 2

        if new_w == src_w and new_h == src_h:
            resized = bgr_frame
        else:
            # Fast nearest/bilinear index resampling in pure NumPy (zero OpenCV dep).
            ys = np.clip((np.linspace(0, src_h - 1, new_h)).astype(np.int32), 0, src_h - 1)
            xs = np.clip((np.linspace(0, src_w - 1, new_w)).astype(np.int32), 0, src_w - 1)
            resized = bgr_frame[np.ix_(ys, xs)]

        canvas = np.zeros((YUNET_INPUT_SIZE, YUNET_INPUT_SIZE, 3), dtype=np.uint8)
        canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = resized
        # YuNet expects float32 NCHW BGR in [0, 255].
        blob = np.transpose(canvas.astype(np.float32), (2, 0, 1))[np.newaxis, :, :, :]

        with self._lock:
            outputs = self._session.run(None, {"input": blob})
        return decode_yunet_outputs(
            outputs,
            timestamp_sec=timestamp_sec,
            src_width=src_w,
            src_height=src_h,
            scale=scale,
            pad_x=pad_x,
            pad_y=pad_y,
            conf_threshold=conf_threshold,
            nms_threshold=nms_threshold,
        )


def analyze_video_faces_and_scenes(
    video_path: Path,
    *,
    detector: YuNetFaceDetector | None,
    start_sec: float,
    end_sec: float,
    sample_fps: float = 2.0,
    max_sampled_frames: int = 180,
    conf_threshold: float = 0.6,
    nms_threshold: float = 0.3,
    scene_cut_threshold: float = 28.0,
    cancel_event: threading.Event | None = None,
) -> SampledFrameAnalysis:
    """Decode bounded sampled frames via PyAV for YuNet face detection & luma scene-cut checks."""
    import av

    started = time.monotonic()
    s_t = max(0.0, float(start_sec))
    e_t = max(s_t + 0.1, float(end_sec))
    interval = 1.0 / max(0.2, float(sample_fps))

    scene_cuts: list[float] = []
    detections: list[FaceDetection] = []
    src_w = 0
    src_h = 0
    sampled = 0
    prev_luma: np.ndarray | None = None
    next_sample_t = s_t

    with av.open(str(video_path)) as container:
        if not container.streams.video:
            raise FaceDetectionError("Video file has no video stream.")
        vstream = container.streams.video[0]
        src_w = int(vstream.width or 0)
        src_h = int(vstream.height or 0)
        if s_t > 0.0 and vstream.time_base is not None:
            container.seek(int(s_t / float(vstream.time_base)), stream=vstream, backward=True)

        for frame in container.decode(vstream):
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("Face analysis cancelled.")
            if frame.time is None:
                continue
            ft = float(frame.time)
            if ft < s_t:
                continue
            if ft > e_t or sampled >= max_sampled_frames:
                break
            if ft + 1e-4 < next_sample_t:
                continue

            next_sample_t = ft + interval
            sampled += 1
            rel_t = round(ft - s_t, 4)

            # Lightweight scene-cut detection on 64x36 grayscale luma.
            small_gray = frame.reformat(width=64, height=36, format="gray").to_ndarray().astype(np.float32)
            if prev_luma is not None:
                mad = float(np.mean(np.abs(small_gray - prev_luma)))
                if mad >= scene_cut_threshold:
                    scene_cuts.append(rel_t)
            prev_luma = small_gray

            if detector is not None:
                # Reformat to bounded BGR size preserving aspect ratio (faster CPU inference).
                scale = min(1.0, YUNET_INPUT_SIZE / max(1, max(src_w, src_h)))
                dw = max(2, int(round(src_w * scale)))
                dh = max(2, int(round(src_h * scale)))
                bgr = frame.reformat(width=dw, height=dh, format="bgr24").to_ndarray()
                # Remap detections cleanly to true source dimensions (not downscaled dw/dh).
                dets = detector.detect_bgr_array(
                    bgr,
                    timestamp_sec=rel_t,
                    conf_threshold=conf_threshold,
                    nms_threshold=nms_threshold,
                )
                for d in dets:
                    detections.append(
                        FaceDetection(
                            timestamp_sec=d.timestamp_sec,
                            x=round(d.x_norm * src_w, 2),
                            y=round(d.y_norm * src_h, 2),
                            w=round(d.w_norm * src_w, 2),
                            h=round(d.h_norm * src_h, 2),
                            x_norm=d.x_norm,
                            y_norm=d.y_norm,
                            w_norm=d.w_norm,
                            h_norm=d.h_norm,
                            confidence=d.confidence,
                            landmarks=tuple(
                                (round(lx / dw * src_w, 2), round(ly / dh * src_h, 2))
                                for lx, ly in d.landmarks
                            ),
                            source_width=src_w,
                            source_height=src_h,
                        )
                    )

    return SampledFrameAnalysis(
        frame_count=sampled,
        source_width=src_w,
        source_height=src_h,
        sample_fps=sample_fps,
        scene_cuts=tuple(scene_cuts),
        detections=tuple(detections),
        processing_duration_sec=round(time.monotonic() - started, 4),
    )
