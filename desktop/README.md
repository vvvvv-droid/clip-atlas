# ClipAtlas Studio v0.3.0 (Win11 Desktop + Real-Time EN鈫抁H Subtitle Translator)

**ClipAtlas Studio** 鏄熀浜?`clip-atlas` 鏋勫缓鐨?**Windows 11 鏋佽嚧杞婚噺鍖栨闈㈠簲鐢?*锛氫竴杈规挱鏀句换鎰忚嫳鏂囪棰戯紝涓€杈归€氳繃 Win11 鍘熺敓 WASAPI Loopback锛堥浂铏氭嫙澹板崱锛夊疄鏃惰瘑鍒苟缈昏瘧涓虹數褰辩骇鍙岃鎮诞涓枃瀛楀箷锛岀湅瀹屼竴閿鍑轰负 `clip-atlas` 浜や簰寮忕绾?HTML 鐩綍涔︺€佸弻璇?`.srt` / `.vtt` 鎴?Markdown 绗旇銆?
## 鏍稿績浜偣

- **鏋佽嚧杞婚噺鍖栵紙`47.24 MB` 瀹夎鍖?/ `72 MB` 闂茬疆鍐呭瓨锛?*
  - 鍩虹瀹夎鍖呬笉鍚?735 MB NVIDIA cuBLAS 鍐椾綑锛岄噰鐢?PyInstaller `--onedir` 绮剧粏鍓灊锛堢函 NumPy Type-II DCT 鏇夸唬 SciPy銆侀浂 PyAV 鍐椾綑锛? Inno Setup 6 `lzma2/ultra64` 鍥哄疄鍘嬬缉銆?  - **鎸夐渶 RTX GPU 鍔犻€?*锛氳嚜鍔ㄦ帰娴嬫湰鏈?CUDA 12 / 骞跺湪璁剧疆鎶藉眽鏀寔 **1 閿寜闇€瀹夎/鍗歌浇 RTX GPU 鍔犻€熷寘**锛屽湪 RTX 5060 Laptop GPU 涓婂疄娴?25 绉掕嫳鏂囧師澹板钩鍧囨祦寮?ASR 寤惰繜 **`70.2 ms`**锛堝崟閬?57脳 瀹炴椂锛夛紱鏃犵嫭鏄捐嚜鍔ㄦ棤缂濆洖閫€ CPU `int8`銆?  - **鐪熷疄鍐呭瓨鍥炴敹**锛氶噰鐢?Win11 `PrivateWorkingSetSize` 瀹炴椂鐩戞帶锛屽仠姝㈠悗绌洪棽鑷姩鍗歌浇妯″瀷涓庢樉瀛橈紙榛樿 120s锛夛紝骞舵敮鎸?1 閿墜鍔ㄩ噴鏀俱€?- **鐢靛奖绾ч槻闂睆鎮诞鍙岃瀛楀箷**
  - **璇箟鏁村彞鑱氬悎 + 绋虫€侀槻闂ā寮?*锛氬熀浜?Silero VAD (`silero_vad_v6.onnx`) + 娈嬪彞缁帴鍚堝苟锛屽交搴曟秷闄ゅ崐鍙ユ埅鏂笌鑽夌鍙嶅鏀瑰啓銆?  - **鏅鸿兘闃呰鍋滅暀闃熷垪锛坄SubtitleReadingBuffer`锛?*锛氭寜涓枃瀛楁暟淇濊瘉姣忓彞闃呰鍋滅暀鏃堕暱锛坄鎱㈣` / `鏍囧噯` / `绱ц窡` 涓夋。锛夛紝榛樿 **`2 琛宍锛堟敮鎸?`1 / 2 / 3 琛宍锛夊钩婊戜笂婊戞粴鍔?*锛屽簳閮ㄧ嫭绔嬪惉鍐欏井鏉＄粷涓嶈鍐欏凡瀹氱涓枃銆?  - **鎮仠瀹氭牸 + 绉掔骇鍥炵湅 + 榧犳爣绌块€?*锛氶紶鏍囨偓鍋滆嚜鍔ㄥ畾鏍奸槄璇伙紱婊氳疆 / `鈼€ 鈻禶 / 鍏ㄥ眬蹇嵎閿?**`Alt+Shift+鈫?/ 鈫揱** 鍥炵湅鏈€杩?40 鍙ワ紱**`Alt+Shift+L`** 寮€鍚湡 Win32 榧犳爣绌块€忛攣瀹氾紙`WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT`锛夛紝鍏ㄥ睆鐪嬭棰戠粷涓嶆姠鐒︾偣銆佷笉璇Е杩涘害鏉°€?- **Google Material 3 鏋佺畝妗岄潰鐣岄潰**
  - 浠呫€?*瀹炴椂缈昏瘧**銆?銆?*鐩綍涔﹀埗浣?*銆嶄袱鏍忥紝娴呰壊/娣辫壊涓婚涓€閿垏鎹紝鏀寔瀹炴椂瀛楀箷鎼滅储銆佲瓙 鏍囨槦閲嶇偣銆佸弻鍑诲師鍦版牎瀵广€佷互鍙?`HTML / SRT / VTT / Markdown` 鍥涙牸寮忓鍑恒€?  - 涓夌骇鑻辫瘧涓紩鎿庯細鍏嶉厤缃?Keep-Alive 鐩磋瘧锛堝甫澶氭簮鐔旀柇鍥為€€锛夈€丱penAI / DeepSeek / Qwen / Gemini 鍏煎 API锛? 鍙ヤ笂涓嬫枃 + 鍙紪杈戞湳璇〃 Glossary锛夈€佹湰鍦?Ollama銆?
## 鐣岄潰棰勮

| 涓荤晫闈紙Google MD3 娴呰壊锛?| 鎮诞鍙岃瀛楀箷锛? 琛屾粴鍔?+ 鐙珛鍚啓鏉★級 |
| :---: | :---: |
| ![Main Light](docs/screenshots/01_live_light_main.png) | ![Overlay 2-Line](docs/screenshots/06_overlay_2line_rolling_draft.png) |

| 鎮仠瀹氭牸 + 闆堕伄鎸″井宸ュ叿鏍?| 杞婚噺鍖栦笌鍔犻€熺鐞嗚缃娊灞?|
| :---: | :---: |
| ![Overlay Hover Freeze](docs/screenshots/07_overlay_hover_freeze_toolbar.png) | ![Lightweight Settings](docs/screenshots/03_settings_drawer_lightweight.png) |

## 鏈湴杩愯涓庢墦鍖咃紙Windows 11锛?
```powershell
cd desktop
uv sync --extra dev --extra build
# 濡傞渶鏈満寮€鍙戞湡鐩存帴鍚敤 RTX CUDA 12 鍔犻€燂紙鍙€夛級锛?# uv sync --extra dev --extra build --extra cuda

# 鍚姩妗岄潰搴旂敤
.\.venv\Scripts\python.exe app_main.py

# 杩愯鍏ㄩ噺娴嬭瘯锛?1 椤癸細鍚庣 + Playwright 鍋滅暀鍘嬫祴 + 鐪熷疄璇煶楠屾敹锛?.\.venv\Scripts\pytest.exe -vv tests/test_live_pipeline.py tests/test_desktop_ui_e2e.py

# 涓€閿瀯寤鸿秴杞婚噺 Win11 瀹夎鍖咃紙闇€瀹夎 Inno Setup 6锛?powershell -ExecutionPolicy Bypass -File packaging\build_win11.ps1
```

## 鏂囨。涓庨獙鏀舵姤鍛?
- [GitHub 楂樻槦鍚岀被椤圭洰璋冪爺涓庢灦鏋勫€熼壌](docs/GITHUB_BENCHMARK_AND_ARCHITECTURE.md)
- [Neon XHigh 娣卞害瀹℃牳涓?100x 鏀归€犺摑鍥綸(docs/NEON_DEEP_AUDIT_AND_100X_PLAN.md)
- [v0.3.0 鏋佽嚧鐦﹁韩涓庡彲璇绘€у疄娴嬫姤鍛奭(docs/V03_LIGHTWEIGHT_AND_READABILITY_REPORT.md)
