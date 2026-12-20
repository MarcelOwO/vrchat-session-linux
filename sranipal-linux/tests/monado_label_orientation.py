"""Compare a production fit cue to the private Monado framebuffer in each eye."""
import ctypes
from unittest.mock import patch

import numpy as np


def coarse_appearance(rgb):
    # Average small patches to compare the high-resolution upload with the
    # compositor's much smaller, resampled quad.
    rgb = rgb.astype(float)
    # Luminance captures the label itself. Green minus red captures the
    # asymmetric progress bar and position marker independently of text.
    features = np.stack([rgb.mean(axis=2), rgb[:, :, 1] - rgb[:, :, 0]], axis=2)
    return np.array([[col.mean(axis=(0, 1)) for col in np.array_split(row, 24, axis=1)]
                     for row in np.array_split(features, 6)])


def verify_fit_label(presenter, framebuffer, wait_for):
    original = presenter._check
    texture = None

    def capture_upload(name, *args):
        nonlocal texture
        if name == 'raw':
            _, data, width, height, channels = args
            texture = np.frombuffer(ctypes.string_at(data, width*height*channels), np.uint8)
            texture = texture.reshape(height, width, channels)[:, :, :3]
        return original(name, *args)

    # The real upright cue includes the text, a height marker and a
    # partially filled progress bar. Capture the actual RGBA sent to the helper.
    with patch.object(presenter, '_check', capture_upload):
        presenter.show_fit_cue('up', .36, marker=('height', .2))
    try:
        def label_regions():
            regions = []
            for eye in np.hsplit(framebuffer(), 2):
                # The opaque board is gray; the HelloXR scene background and
                # cubes are colored. Exclude pixels beyond the central viewport.
                height, width, _ = eye.shape
                roi = eye[height//3:2*height//3, width//5:4*width//5]
                gray = np.ptp(roi, axis=2) <= 1
                y, x = np.nonzero(gray)
                if len(x) < 100:
                    return None
                panel = roi[y.min():y.max()+1, x.min():x.max()+1]
                if not 5 < panel.shape[1]/panel.shape[0] < 8:
                    return None
                regions.append(panel)
            return regions

        panels = wait_for(label_regions, 'opaque fitting label in both eye viewports')
        reference = coarse_appearance(texture)
        orientations = {'upright': reference, 'mirrored_lr': reference[:, ::-1],
                        'mirrored_ud': reference[::-1], 'rotated_180': reference[::-1, ::-1]}
        result = []
        for panel in panels:
            measured = coarse_appearance(panel[:, :, ::-1])  # XWD stores BGR.
            scores = {}
            for name, grid in orientations.items():
                correlations = [np.corrcoef(measured[:, :, i].ravel(), grid[:, :, i].ravel())[0, 1]
                                for i in range(2)]
                scores[name] = round(float(np.mean(correlations)), 3)
            best_alternative = max(scores[name] for name in orientations if name != 'upright')
            if not scores['upright'] > max(.65, best_alternative + .1):
                raise RuntimeError(f'Fitting label orientation mismatch in eye {len(result)}: {scores}')
            result.append({'size_px': [panel.shape[1], panel.shape[0]], 'correlations': scores})
        return result
    finally:
        presenter.end_fit()
