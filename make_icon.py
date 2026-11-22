"""生成 AI 语音教练图标 app.ico：LOL 深蓝金配色，麦克风+声波。"""
from PIL import Image, ImageDraw

S = 512  # 高分辨率画布，缩小后边缘平滑
NAVY = (10, 20, 40, 255)        # LOL 深蓝底
NAVY_HI = (18, 36, 66, 255)     # 底色高光
GOLD = (200, 170, 110, 255)     # LOL 金
GOLD_HI = (240, 214, 150, 255)  # 亮金

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圆角方形底 + 双层金边（纯色，ImageDraw 不做透明混合）
R = 110
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=R, fill=NAVY)
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=R, outline=GOLD, width=14)
d.rounded_rectangle([34, 34, S - 34, S - 34], radius=R - 24, outline=(90, 82, 60, 255), width=4)

cx = 200  # 麦克风中轴（偏左，右侧留给声波）

# 麦克风头（胶囊）
d.rounded_rectangle([cx - 62, 118, cx + 62, 300], radius=62, fill=GOLD)
d.rounded_rectangle([cx - 62, 118, cx + 62, 300], radius=62, outline=GOLD_HI, width=8)
# 咪头格栅线
for y in (170, 210, 250):
    d.line([cx - 40, y, cx + 40, y], fill=NAVY, width=10)

# 集音弧（U 形架）
d.arc([cx - 100, 150, cx + 100, 350], start=15, end=165, fill=GOLD, width=26)
# 立杆与底座
d.rounded_rectangle([cx - 13, 348, cx + 13, 408], radius=12, fill=GOLD)
d.rounded_rectangle([cx - 78, 400, cx + 78, 428], radius=14, fill=GOLD)

# 右侧三道声波（渐强，控制在边框内）
for i, (rr, w) in enumerate(((55, 20), (100, 22), (145, 24))):
    box = [318 - rr, 262 - rr, 318 + rr, 262 + rr]
    color = GOLD_HI if i == 2 else GOLD
    d.arc(box, start=-48, end=48, fill=color, width=w)

img.save(
    "app.ico",
    sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
)
img.resize((256, 256)).save("app_preview.png")
print("app.ico / app_preview.png 已生成")
