"""Build the fitting text masks and original Linux artwork for the calibration result board."""
from pathlib import Path

import cv2
import numpy as np


LABELS = {
    'height': 'Center the headset over your eyes',
    'up': 'Move the headset up',
    'down': 'Move the headset down',
    'ipd': 'Adjust the lens spacing',
    'clockwise': 'Turn the IPD dial clockwise',
    'counterclockwise': 'Turn the IPD dial counterclockwise',
    'aligned': 'Hold still',
    'no-data': 'Both eyes must be visible',
    'height-ok': 'Headset height aligned',
    'ipd-ok': 'Lens spacing aligned',
    'ready': 'Follow the five targets',
    'running-hint': 'Look at the dot.',
}


def result_board(success):
    # Scene RectTransforms are in canvas pixels at 0.0014 m per pixel.
    width, height = 658, 519
    board = np.zeros((height, width, 4), dtype=np.uint8)
    accent = (86,217,246,255) if success else (222,45,45,255)
    title = 'Calibration Successful!' if success else 'Calibration Failed!'
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = cv2.getFontScaleFromHeight(font, 34, 2)
    (text_w, text_h), _ = cv2.getTextSize(title, font, scale, 2)
    cv2.putText(board, title, (round(width/2-2.14-text_w/2), round(height/2-78+text_h/2)),
                font, scale, accent, 2, cv2.LINE_AA)

    # Draw the eye, framing brackets and status badge independently of the
    # Unity textures. Each center and extent follows its scene image rect.
    cx, cy = width//2, round(height/2+91)
    light, dark = (179,190,204,255), (60,73,92,255)
    for dx in (-1,1):
        for dy in (-1,1):
            corner = (cx+dx*88, cy+dy*88)
            cv2.line(board, (cx+dx*53, corner[1]), corner, light, 4, cv2.LINE_AA)
            cv2.line(board, corner, (corner[0], cy+dy*53), light, 4, cv2.LINE_AA)
    cv2.ellipse(board, (cx,cy), (84,51), 0,0,360, dark, -1, cv2.LINE_AA)
    cv2.circle(board, (cx,cy), 43, light, 6, cv2.LINE_AA)
    cv2.circle(board, (cx,cy), 17, (213,226,242,255), -1, cv2.LINE_AA)
    bx, by = round(width/2+41.6), round(height/2+132.6)
    cv2.circle(board, (bx,by), 27, accent, -1, cv2.LINE_AA)
    white = (255,255,255,255)
    if success:
        cv2.polylines(board, [np.array([(bx-13,by), (bx-4,by+9), (bx+13,by-11)], dtype=np.int32)],
                      False, white, 4, cv2.LINE_AA)
    else:
        cv2.line(board, (bx,by-13), (bx,by+3), white, 5, cv2.LINE_AA)
        cv2.circle(board, (bx,by+12), 3, white, -1, cv2.LINE_AA)
    return board


if __name__ == '__main__':
    masks = {}
    for name, label in LABELS.items():
        mask = np.zeros((96, 640), dtype=np.uint8)
        font, scale, thickness = cv2.FONT_HERSHEY_SIMPLEX, 1.05, 2
        (width, height), baseline = cv2.getTextSize(label, font, scale, thickness)
        x, y = (mask.shape[1]-width)//2, (mask.shape[0]+height)//2
        if x < 8 or y+baseline >= mask.shape[0]:
            raise ValueError(f'Label exceeds fitting overlay: {label}')
        cv2.putText(mask, label, (x, y), font, scale, 255, thickness, cv2.LINE_AA)
        masks[name] = mask
    masks['result-success'] = result_board(True)
    masks['result-failure'] = result_board(False)
    assets = Path(__file__).resolve().parents[1] / 'src/sranipal_linux/assets'
    np.savez_compressed(assets/'calibration-fit-labels.npz', **masks)
