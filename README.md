# Lucia mini X

把已停止服務的中華電信 **Lucia Mini（i寶貝）** 智慧音箱，不拆機改造成：

- **AirPlay 音響**
- **語音助理**：按鍵說話。可用 Gemini 或 OpenAI；用 Gemini 時能查天氣、新聞
- **YouTube Music 與 Podcast**：用說的點播，或在設定後台搜尋
- **手機網頁設定 Wi-Fi**：不用 App、不用 SSH
- **設定後台**：用瀏覽器查看狀態、調整音量，選擇 AI 服務並填入自己的金鑰
- **SSH Linux 主機**（Alpine Linux，與原廠系統並存）

> **這是業餘的改裝紀錄，只在一台音箱上測試過，不是一鍵安裝。** 操作有機會讓音箱無法開機，請先備份，風險自負。與中華電信、仁寶及 Google 無關。

**要請 AI 代理協助改裝的話，請讓它先讀 [AGENTS.md](AGENTS.md)**，裡面有規則、逐步指令和檢查方式。

## 最重要的一件事：不要把系統分割區掛成可寫

原廠核心每次開機都會檢查 `system_a` 的簽章。**只要用可寫模式掛載過一次，就算什麼都沒改，下次開機就會卡在青色燈**，沒有 Wi-Fi、USB 或 SSH。

`tools/rootfs_guard.sh` 可以在改動前保存被檢查的區塊、改動後還原並檢查。**它顯示 `safe to reboot` 才能重開機。**

## 按鍵

由左到右：

| 按鍵 | 短按 | 長按 |
|---|---|---|
| 語音 | 開始說話；回答中再按就停止。播放音樂時會先靜音（藍牙會暫停），回答完再繼續 | 5 秒：設定 Wi-Fi |
| 音量－／音量＋ | 調整音量，一格 5，每格有提示音；到最大時改為兩聲低音。播放時快速按兩下換歌：音量＋下一首、音量－上一首。重開機後保留，但最高從 50 開始 | 音量＋ 5 秒：藍牙配對；藍牙關著時會先打開，約 15 秒後開始配對 |
| 靜音 | 播放／暫停；回答中按下會停止回答 | 1 秒：麥克風靜音（紅燈），再長按一次恢復 |

靜音是由程式停止錄音，麥克風硬體並沒有斷電。

| 燈號 | 意思 |
|---|---|
| 綠燈閃一下，並播放開機音效 | 開機完成，可以使用 |
| 橘燈每 2 秒短閃一下 | 連不上 Wi-Fi |
| 藍燈恆亮、橘燈恆亮、綠燈恆亮 | 正在聽、正在思考、正在回答 |
| 紅燈恆亮 | 麥克風靜音 |
| 紅燈連閃三下 | 語音助理出錯或還沒設定 |
| 白燈閃一下 | 音量已經到最大或最小 |
| 藍燈閃爍 | 正在設定 Wi-Fi |
| 紅藍交替閃爍 | 等待藍牙配對 |

## 藍牙

在設定後台的「音箱」頁可以開關藍牙。關閉後手機連不上，重開機也會維持關閉；配對過的手機會記得。

1. 長按音量＋ 5 秒，或在設定後台按「藍牙配對」。燈會紅藍交替閃爍，開放 3 分鐘。
2. 在手機的藍牙設定選「Lucia mini X」。連上後配對會自動關閉。

之後手機可以直接連線，不用再配對。平常附近的裝置搜尋不到音箱，沒有配對過的手機連上會被中斷。只能播放音樂，不能通話。

AirPlay 和藍牙可以同時連著，後播放的會接手，另一邊會暫停。兩者都和音箱共用同一個音量，是否能雙向同步要看手機。

## YouTube Music 與 Podcast

- **用說的**：按語音鍵後說「播放周杰倫的晴天」「我想聽股癌」「播放股癌第 500 集」「暫停」「繼續」「下一首」。需要先設定 AI 服務。
- **用網頁**：設定後台的「點播」可以搜尋、拖曳播放位置，查看並點選接下來的內容。不需要 AI 服務。

歌曲播完會接著播類似的歌，Podcast 會接著播較舊的一集。AirPlay、藍牙和點播，後播放的會接手。不需要 YouTube 或 Apple 帳號，也因此看不到自己的播放清單。

YouTube 沒有提供音箱用的正式介面，這裡用的是 `yt-dlp`，可能不符合 YouTube 的服務條款，也可能因 YouTube 改版而暫時失效，請自行斟酌。取不到歌曲時，音箱會自動更新 `yt-dlp`，每天最多一次。Podcast 使用 Apple 的公開目錄和節目自己的 RSS，不受影響。

已在音箱上播過真的歌曲和 Podcast，從開始找到出聲約 3 到 9 秒。音箱的 Wi-Fi 驅動程式每次連線後會變慢，`boot.sh` 會自動處理，大約要等 20 秒。用說的點 Podcast 也成功過。和 AirPlay、藍牙互相接手，以及播放中用按鍵換歌，還沒實測。

## 設定 Wi-Fi

音箱還在網路上時，可以在設定後台的「音箱」頁按「更換 Wi-Fi」。新的連不上會自動換回來。

音箱沒有網路時，用熱點設定：

1. 長按語音鍵 5 秒。沒有儲存任何 Wi-Fi 時會自動進入。
2. 手機連上 `Lucia-Setup-` 開頭、後面有 6 個英數字的 Wi-Fi，不需要密碼。每台音箱的 6 碼都不同。
3. 在跳出的頁面選 Wi-Fi 並輸入密碼。沒有跳出時，用瀏覽器開 `http://10.77.0.1`。

只支援 2.4 GHz，不支援純 WPA3 或需要帳號登入的網路。連線失敗會自動回到原本的 Wi-Fi。音箱只記得一組 Wi-Fi。

熱點沒有加密，附近的人理論上能攔截設定時輸入的 Wi-Fi 密碼，請設定完就讓它關閉。連上熱點的裝置只能開設定頁，連不到 SSH 和其他服務。

## 設定後台

與音箱在同一個 Wi-Fi 時，用瀏覽器開 `http://lucia-mini.local`（或音箱的 IP）。

- **初始密碼**：`00000000`，每台都一樣，所以同一個 Wi-Fi 的人都進得來。登入後請立刻換掉，換掉前每一頁都會提醒。
- **音箱**：顯示正在播放的 AirPlay 或藍牙歌曲，可以暫停和切換上下首；看 Wi-Fi、IP、AirPlay、藍牙和語音助理的狀態，以及 CPU、溫度、記憶體、儲存空間；調整音量、開關麥克風、試聽目前的聲音。
- **點播**：搜尋並播放 YouTube Music 和 Podcast。封面圖片由瀏覽器直接向 Google 和 Podcast 業者下載。
- **AI 服務**：選 Gemini 或 OpenAI，見下一節。金鑰存好後只顯示前 10 碼，費用由金鑰的帳號負擔。
- **連續對話**（在「音箱」頁，預設關閉）：回答完會亮藍燈，再聽 6 秒，不用再按語音鍵。沒人說話、說「不用了」、點播或靜音時就結束，也可以按語音鍵停止。旁人的聲音也可能被錄到並傳給 AI 服務。
- **測速**（在「音箱」頁）：用 Fast.com、Cloudflare 或 HiNet 測音箱自己的網路，每次最多用掉約 50 MB。
- **裝成 App**：iPhone 用 Safari 的「分享 → 加入主畫面」，Mac 用 Safari 的「檔案 → 加入 Dock」，打開就是點播頁。Android 的 Chrome 只能加捷徑。手機要在家裡的 Wi-Fi 才能用。
- **個人化**：音箱名稱（AirPlay 和藍牙清單上看到的）、所在地點（查天氣用）和助理的個性。
- **外觀**：跟隨系統、淺色或深色，記在這個瀏覽器。
- **密碼**：建議第一次登入就改。忘記時可[恢復原廠設定](#恢復原廠設定)。

後台使用未加密的 HTTP，只適合在自己家裡的網路使用，不要開放到網際網路。

## 選擇 AI

| 選項 | 需要 | 天氣、新聞 |
|---|---|---|
| Gemini | 一組 [Gemini 金鑰](https://aistudio.google.com/apikey) | 可以 |
| OpenAI | 一組 [OpenAI 金鑰](https://platform.openai.com/api-keys) | 不行 |

按「測試並儲存」會實際試一次「聽、想、說」，全部成功才儲存。

**OpenAI 還沒有用真的服務測試過**，只測過 Gemini。設定頁沒有本地 AI 的選項，想接的人請看 [AGENTS.md](AGENTS.md) 自行修改。

## 恢復原廠設定

1. 同時按住語音鍵和靜音鍵 10 秒，音箱會用語音詢問。
2. 20 秒內按一下語音鍵確認。按其他鍵或不按，就會取消。

會清除 Wi-Fi、AI 設定與金鑰、個人化、音量、靜音狀態，後台密碼也會回到初始密碼；程式和 SSH 登入金鑰會保留。完成後自動進入 Wi-Fi 設定。

## 內容

| 路徑 | 用途 |
|---|---|
| `build/lucia_scripts/boot.sh` | 開機腳本：連線、修正權限、啟動各項服務 |
| `build/lucia_scripts/assistant.py` | 按鍵、錄音、播放、恢復原廠設定 |
| `build/lucia_scripts/ai.py` | 連接各家 AI 服務 |
| `build/lucia_scripts/wifi_setup.py` | 設定熱點與網頁、語音提示 |
| `build/lucia_scripts/admin.py` | 設定後台 |
| `build/lucia_scripts/media.py` | 正在播放的歌曲、遙控、共用音量、AirPlay 與藍牙的切換 |
| `build/lucia_scripts/online.py` | YouTube Music 與 Podcast 的搜尋和播放 |
| `build/lucia_scripts/bluetooth.py` | 藍牙喇叭與配對 |
| `build/lucia_scripts/voice/` | 語音提示音檔（由 Gemini 語音模型產生） |
| `build/lucia_scripts/shairport-sync.conf` | AirPlay 設定 |
| `build/lucia_scripts/asound.conf` | 音樂和語音兩條播放通道的設定 |
| `tools/mt8516-nand-reader/` | 免拆機、唯讀的 eMMC 讀取工具，需要 [mtkclient](https://github.com/bkerler/mtkclient) 放在 `tools/mtkclient/` |
| `tools/fastboot_slim_flash.py` | 刷機工具 |
| `tools/make_simg.py` | 製作可刷入的映像與救援映像 |
| `tools/rootfs_guard.sh` | 保存、檢查、還原系統簽章區塊 |

這些 Python 程式都能用 `--selftest` 在電腦上自我檢查。

## 安裝概要

需要熟悉 Linux 與刷機。完整指令見 [AGENTS.md](AGENTS.md)。

1. **備份。** 按住音量＋和音量－再插 USB，進入 BROM 模式，用唯讀工具備份分割區表、`nvram`、`misc`、`boot_a`。`/data` 的檔案也必須備份，但目前沒有現成的工具，做法見 AGENTS.md。
2. **開啟 ADB。** 從自己的 `/data` 備份移除 `retail.flag`，用 `tools/make_simg.py` 做成映像。按住音量＋再插 USB 進入 fastboot，用 `tools/fastboot_slim_flash.py userdata 映像.simg` 寫回。之後 `ADB_LIBUSB=1 adb shell` 就是 root。
3. **安裝 Alpine。** 把 Alpine Linux 3.20 `armv7` minirootfs 解壓到 `/data/lucia/alpine`，安裝 `shairport-sync avahi openssh dbus alsa-utils python3 ffmpeg py3-pip`，再用 `pip install --break-system-packages yt-dlp` 安裝 yt-dlp。`shairport-sync.conf` 放到 Alpine 的 `/etc/`，自己的 SSH 公鑰放到 `/root/.ssh/authorized_keys`，並關閉密碼登入。
4. **放入程式。** `boot.sh`、`assistant.py`、`ai.py`、`media.py`、`online.py`、`bluetooth.py`、`wifi_setup.py`、`admin.py`、`boot.wav`、`voice/` 放到 `/data/lucia/`。
5. **語音助理。** 在設定後台選 AI 服務、填入金鑰和所在地點。
6. **開機自動啟動。** 要在 `system_a` 加入 `lucia-custom.service`，**這一步會破壞簽章**，必須用 `tools/rootfs_guard.sh` 還原並檢查，也要先做好救援映像。還原功能只在映像檔上測試過，沒有把握請不要做，改為每次開機後手動執行 `/data/lucia/boot.sh`。

## 踩過的坑

### 開機與刷機

- **改完系統分割區，當下一切正常，不代表能開機。** 簽章只在開機時檢查，我改完後沒有馬上重開機，後來重開才發現卡在青色燈。
- 進刷機模式和開機失敗都是青色燈恆亮，要看 USB 裝置編號才分得出來：`0e8d:201c` 是刷機模式。
- 開不了機時，刷機模式（按住音量＋插 USB）仍然能用。我就是用它寫回 6 個 4 KB 區塊救回來的。
- 這台的 bootloader 會跳過 sparse 映像的 FILL 區塊，卻仍回報成功，所以請用附的刷機工具。
- Google 新版的 `fastboot` 會送出這台不回應的指令，然後卡住。
- 用指令重開機時，關機可能要 90 秒以上，不要急著拔電。

### 聲音

- 喇叭有兩條通道：`hw:0,6` 放音樂、`hw:0,9` 放語音，取樣率必須相同；`hw:0,0` 能播放但沒有聲音。
- 功放音量只接受 10 的倍數，其他值會變成靜音。5、15、25 這些值是功放設在上一階，再用軟體降半階。
- `shairport-sync` 要設 `use_precision_timing = "no"`，否則一播放就當掉。
- Gemini 語音的結尾可能附有 C2PA 簽章資料，直接播放會是刺耳的雜訊。
- 語音提示分開生成時，每句聽起來像不同人。要一次錄完，再依停頓切開。
- 語氣要放在 `speechMetadata.style`，寫在文字裡會被唸出來。

### 網路與系統

- 原廠程式每次開機都會把 `/data` 的權限改成 775，`boot.sh` 會改回來，否則 SSH 無法啟動。
- 拔電後可能留下舊的 `dbus.pid`，導致 AirPlay 找不到音箱，所以 `boot.sh` 會先刪除。
- AirPlay 識別碼取自第一張網卡；`ifb0` 的位址每次開機都隨機，清單會一直多出同名的音箱，所以 `boot.sh` 會移除它。
- 直接用 `wlan0` 開熱點會失敗。要先對 `/dev/wmtWifi` 寫入 `AP`，它會另外建立 `ap0`，原本的 Wi-Fi 也不會斷。

## 授權

[GPL-3.0](LICENSE)。
