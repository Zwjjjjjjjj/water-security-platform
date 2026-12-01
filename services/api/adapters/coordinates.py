"""坐标换算 —— 与前端 `scenes.config.v2.ts` 的 `OBLIQUE_FIT` 严格一致。

【为什么必须有这个模块，且必须与前端逐位一致】

场景层按 `view_u / view_v` 画图，数据层按 `east_m / north_m` 算观测。
两条链路必须指向**同一个物理位置**，否则符号会偏离底图几十像素。

前端定义（`apps/es-big-screen/src/water-security/integration/scenes.config.v2.ts`）：

    OBLIQUE_FIT.ref = { eMin:-2600, eMax:1000, nMin:2900, nMax:5100 }
    OBLIQUE_FIT.img = { x0:0, y0:40, x1:1536, y1:1000 }
    OBLIQUE_NAT_W = 1536, OBLIQUE_NAT_H = 1024

    a = (img.x1 - img.x0) / (ref.eMax - ref.eMin)   = 1536/3600
    d = -(img.y1 - img.y0) / (ref.nMax - ref.nMin)  = -960/2200
    e = img.x0 - a * ref.eMin
    f = img.y0 - d * ref.nMax

    enuToImage(e, n)  = [a*e + e_off, d*n + f]
    imageToEnu(x, y)  = 逆矩阵

【易错点 —— 图片内容区 ≠ 整幅图片】

图片内容区 y ∈ [40, 1000]（上方 40px 是天空/远山），
但归一化 `view_v` 必须以**原生图片高度 1024** 做除数，不是内容区高度 960。
搞混会导致纵向整体偏移约 4%。

【为什么这里不 import 前端代码】

前端是 TypeScript、后端是 Python，跨语言复用只能靠「同一份公式 + 双向校验」。
`scripts/verify_contract_roundtrip.py` 里有往返无损断言，
任何一方改了公式而另一方没改，CI 会立刻报错。
"""

from __future__ import annotations

from typing import Tuple

# ---------------------------------------------------------------------------
# 常量（与前端 OBLIQUE_FIT / oblique-fit.ts 保持一致）
# ---------------------------------------------------------------------------

REF_E_MIN = -2600.0
REF_E_MAX = 1000.0
REF_N_MIN = 2900.0
REF_N_MAX = 5100.0

IMG_X0 = 0.0
IMG_Y0 = 40.0
IMG_X1 = 1536.0
IMG_Y1 = 1000.0

MAP_W = 1536
MAP_H = 1024

# 仿射系数
_A = (IMG_X1 - IMG_X0) / (REF_E_MAX - REF_E_MIN)
_D = -(IMG_Y1 - IMG_Y0) / (REF_N_MAX - REF_N_MIN)
_E = IMG_X0 - _A * REF_E_MIN
_F = IMG_Y0 - _D * REF_N_MAX


def enu_to_image(east: float, north: float) -> Tuple[float, float]:
    """ENU（米）→ 斜视图片原生像素。"""
    return (_A * east + _E, _D * north + _F)


def image_to_enu(img_x: float, img_y: float) -> Tuple[float, float]:
    """斜视图片原生像素 → ENU（米）。"""
    det = _A * _D
    if abs(det) < 1e-9:
        return (0.0, 0.0)
    dx = img_x - _E
    dy = img_y - _F
    return ((_D * dx) / det, (_A * dy) / det)


def enu_to_uv(east: float, north: float) -> Tuple[float, float]:
    """ENU（米）→ 底图归一化坐标（0~1，以原生图片尺寸为基准）。"""
    img_x, img_y = enu_to_image(east, north)
    return (img_x / MAP_W, img_y / MAP_H)


def uv_to_enu(u: float, v: float) -> Tuple[float, float]:
    """底图归一化坐标 → ENU（米）。"""
    return image_to_enu(u * MAP_W, v * MAP_H)


def clamp_uv(u: float, v: float) -> Tuple[float, float]:
    """把归一化坐标夹到 [0, 1]。

    【什么时候需要】
    目标可能落在底图内容区之外（实测 T004 的 view_u ≈ 1.0127，
    即东侧超出参考窗口）。契约允许 view_u 最大 1.2，
    但若前端把它当 0~1 用（如乘容器宽高），就会溢出画面。
    """
    return (max(0.0, min(1.0, u)), max(0.0, min(1.0, v)))
