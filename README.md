# TikTok Live Events
Connect to a TikTok Live Stream & Receive Events and Full Chat Details
![image](https://github.com/gitagogaming/TikTok-Live-Events--TouchPortal/assets/76603653/cb59acf0-e6e5-4e99-91d3-ff001a75184d)

![image](https://github.com/gitagogaming/TikTok-Live-Events--TouchPortal/assets/76603653/5be10c6f-5628-4792-a8b7-e16daa5eaea3)

## Features
- **Stream Metrics & Status:** Plugin connection status, live Share URL, viewer count, like count, follower count, and Top 5 Viewers (name, user ID, coins given).
- **Recent Chat Messages (Message 1–5):** Stores the last 5 chat messages with each sender's `Username`, `UserID`, `Message`, `Followers`, `FollowerRole`, and `Avatar`.
- **Supported TouchPortal Events & States:**
  - `New Follower`
  - `New Like` (`TimesLiked`)
  - `New Share` & `New More Share` (`Amount`)
  - `New Comment` (`Message`)
  - `New Gift` (`TotalGifts`, `GiftID`, `GiftName`, `DiamondCount`)
  - `New Join` (`ThroughShare`)
  - `New Envelope` (`Coins`)
  - `New Emote` (`EmoteID`, `EmoteImage`)
  - `New Question` (`Question`)
  - `User Ranking Update` (`Name`, `UserID`, `Rank`, `Label`)
  - `Stream Ranking Update` (`Type`, `Rank`, `Label`)
  - `Mic Battle Started` / `Mic Battle Updated` (`Status`, `Users`, `Host1`/`Host2` `UserID` & `Points`)

## Settings & Actions
- **TikTok Username:** Target TikTok creator username.
- **Auto Connect:** Set to `True` to automatically connect when TouchPortal starts.
- **Enable Web Dashboard / Web Dashboard Port:** Set `Enable Web Dashboard` to `True` to automatically start the live web dashboard & OBS overlay on the configured port (default `8080`) when TouchPortal starts.
- **Big Gift Diamond Threshold / Chat Command Cooldown (sec):** Configure minimum diamonds for `Big Gift` alerts (default `100`) and per-command cooldown in seconds (default `3`).
- **Blocked Words / Block Links in Chat & TTS:** Filter unwanted words or URLs from chat history, TTS, and OBS Overlay.
- **OBS WebSocket URL / Password / OBS Auto Connect:** Connect directly to OBS Studio 28+ WebSocket v5 for automated scene switching and temporary source toggles.
- **Actions:**
  - `TikTok | Connect / Disconnect`
  - `TikTok | Set Username`
  - `TikTok | Clear Chat & Session`
  - `TikTok | Trigger Test Event` (`Comment`, `Follower`, `Like`, `Gift`, `Share`, `Command`, `BigGift`)
  - `TikTok | Set Live Goal` (`Diamonds`, `Followers`, `Likes`)
  - `TikTok | Reset Session Leaderboard`
  - `TikTok | Start Chat Poll` / `Stop Chat Poll` (`!1` / `!2`)
  - `TikTok | Start Giveaway` / `Draw Giveaway Winner` / `Stop Giveaway` (`!katil`)
  - `TikTok | OBS Switch Scene` / `OBS Trigger Source`
  - `TikTok | Add Loyalty Points` / `Reset Loyalty Points` (`!puan`, `!top` persisted in SQLite `data/stream_data.db`)
  - `TikTok | Pin Latest Message` / `Unpin Message`
  - `TikTok | Send Overlay Announcement` (`TriggerTimerAnnouncement`)
  - `TikTok | Spin Wheel of Fortune` / `Complete Next Reward Redemption` (`!cark`, `!odul`)
  - `TikTok | Set Chat Slow Mode` / `Send Discord Webhook`

## Web Paneli, OBS Overlay & Bulut (Docker / Render)
- **Canlı Web Paneli (`TR / EN`):** `python3 web_server.py --port 8080` (veya `--auth-token <token>` ile korumalı, ya da TouchPortal ile `python3 main.py --web`) ile başlatılır; canlı sohbet, Top 5 izleyici, yayın hedefleri (Live Goals), oturum lider tablosu, kalıcı sadakat puanı (`!puan`/`!top`), **Sadakat Mağazası (`!odul` / `!redeem`) & Çarkıfelek (`!cark`)**, hediye bazlı ses/TTS/OBS tetikleyicileri, özel `!komut` yanıtları & zamanlı duyurular (Timers), **Yavaş Mod (Slow Mode), Yeni Takipçi Hoş Geldin & Discord Webhook bildirimleri**, **JSON Yedekle & Geri Yükle**, canlı izleyici/yorum grafiği & oturum geçmişi (CSV dışa aktarım dahil), canlı anket (`!1`/`!2`), çekiliş (`!katil`), moderasyon filtresi, mesaj/soru sabitleme (`📌`), doğrudan OBS WebSocket v5 kontrolü, JSON/CSV dışa aktarım ve **Canlı Önizlemeli OBS Overlay URL Oluşturucu** sunar.
- **OBS Browser Source Overlay (`docs/overlay.html`):** Şeffaf arka planlı OBS yayın ekranı (`?hide=chat|top|stats|alerts|goals|leaderboard|poll|pinned|customalert|fx|wheel`, `?multigoal=1`, `?theme=dark|neon|minimal`, `?accent=25f4ee`, `?font=sans|rounded|mono|display`, `?scale=0.7..1.5`, `?volume=0.0..1.0`, `?ttsrate=0.7..1.5`, `?lang=tr|en`, `?tts=1`, `?sound=1`, `?backend=https://...`, `?demo=1` parametrelerini destekler; FIFO alert kuyruğu, dönen çarkıfelek, moderatör/takipçi rozetleri ve konfeti FX içerir).
- **Örnek TouchPortal Sayfası:** `Sample-Pages/TikTok-Live-v130-sample.tpz2` ile yaygın kullanılan aksiyon ve state'leri TouchPortal'a tek tıkla içe aktarabilirsiniz. Örnek sayfa eklentinin tüm kataloğunu kapsamaz; güncel liste için `entry.tp` ve web panelindeki katalog esas alınmalıdır.
- **GitHub Pages (`docs/`):** Statik katalog + Demo Simülatörü sunar; "Uzak Python Sunucusu URL" alanıyla çalışan bir `web_server.py` örneğine doğrudan bağlanabilir.
- **Docker / Render:** `Dockerfile` ve `render.yaml` ile bulut sunucularında tek komutla çalıştırılabilir (`docker build -t tiktok-live-web . && docker run -p 8080:8080 tiktok-live-web`).

## GitHub Actions Otomasyonu
- **`.github/workflows/ci.yml`:** Her push ve PR'da Python testlerini, `entry.tp` doğrulamasını ve `docs/data/plugin-catalog.json` güncel kontrolünü çalıştırır.
- **`.github/workflows/pages.yml`:** Python ile `scripts/generate_web_data.py` çalıştırıp `docs/` arayüzünü GitHub Pages'e yayınlar.
- **`.github/workflows/build.yml`:** Windows, macOS ve Linux için `.tpp` paketlerini derler; PR/release/manual çalıştırmalarda paketlenen executable'ı izole DB ve fake local TouchPortal peer ile smoke-test eder. PR çalıştırmaları release'a upload yapmaz.

### Dashboard Rate Limit & Reverse Proxy
Dashboard auth, explicit olarak hatalı ve boş olmayan kimlik bilgilerini IP başına **15 dakikada 5 deneme** ile sınırlar; boş/eksik token deneme bütçesi tüketmez. Süresi dolan IP kayıtları sonraki limiter aktivitesinde temizlenir.

`X-Forwarded-For` varsayılan olarak yok sayılır. Yalnızca gerçek reverse proxy'leriniz varsa bunların IP/CIDR'lerini açıkça yapılandırın:

```bash
# Ortam değişkeni: virgülle ayrılmış IP veya CIDR listesi
TIKTOK_DASHBOARD_TRUSTED_PROXIES="10.0.0.0/8,192.168.1.10" python3 web_server.py --port 8080

# Eşdeğer CLI kullanımı; her proxy için parametreyi tekrarlayabilirsiniz
python3 web_server.py --port 8080 --trusted-proxy 10.0.0.0/8 --trusted-proxy 192.168.1.10
```

Proxy, kendisine gelen isteğin **hemen öncesindeki client IP'sini `X-Forwarded-For` zincirinin sağına eklemelidir**. Uygulama zinciri sağdan sola kontrollü biçimde yürür; doğrudan gelen ve güvenilmeyen peer'lerin header ile limiter kimliğini değiştirmesine izin vermez. Tekrarlanan `X-Forwarded-For` alanları wire sırasıyla birleştirilerek tek zincir gibi değerlendirilir; sol uçtaki spoofed değerler ayrı limiter bütçesi oluşturamaz. `0.0.0.0/0` gibi bütün interneti güvenmek yerine yalnızca proxy IP'lerini listeleyin. Geçersiz IP/CIDR yapılandırması sunucunun başlamasını hata vererek durdurur. `::ffff:127.0.0.1/128` gibi IPv4-mapped IPv6 girdileri eşdeğer IPv4 adres/CIDR'ına normalize edilir; native IPv6 ağları değiştirilmez. `--host ::1` gibi IPv6 literal'lerinde dashboard IPv6 socket açar.

## Development & Testing
```bash
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
tppsdk -g TPPEntry.py -o entry.tp
tppsdk -v entry.tp
python3 scripts/generate_web_data.py
python3 web_server.py --port 8080
python3 build.py
python3 scripts/smoke_artifact.py
```

`smoke_artifact.py` çalışma dizininde tam olarak bir `.tpp` bekler (veya `--tpp PATH` alır). Paketi geçici dizine açar, executable `--help` ve `--web` modlarını fake local TouchPortal pair/closePlugin ile çalıştırır; health, HTML ve catalog yanıtlarını doğrular. Fake peer için `127.0.0.1:12136` boş olmalıdır; gerçek TouchPortal açıkken çalıştırmayın. Bu kontrol gerçek TikTok, OBS veya TouchPortal bağlantısı ya da sertifikasyonu anlamına gelmez.

Optional isolated compatibility checks (test dependencies are not added to the plugin):

```bash
# Real TikTokLive 7 protobuf objects and a no-network mock client lifecycle.
# Production remains pinned to TikTokLive 5.0.8; this is not a live migration test.
python3 -m pip install --target /tmp/tiktok-v7-packages TikTokLive==7.0.1
TIKTOK_V7_TEST_PATH=/tmp/tiktok-v7-packages python3 -m unittest -v tests.test_tiktok_v7_compat

# SSE reconnect/parser checks: numeric and all HTTP-date Retry-After forms,
# malformed-header fallback, offline/online pause, backoff, CRLF and cleanup.
node --test tests/sse_reconnect_regressions.mjs

# Actual dashboard/overlay scripts in jsdom, including stale-401, cross-tab
# storage and pre-event auth races. CI runs this same isolated check.
npm install --prefix /tmp/tiktok-jsdom --no-audit --no-fund jsdom@26.1.0
TIKTOK_JSDOM_PATH=/tmp/tiktok-jsdom/node_modules/jsdom python3 -m unittest -v tests.test_browser_regressions

# Actual dashboard/overlay HTML and JS in real Chromium, with local HTTP/SSE mocks.
# Covers auth, cross-tab storage sync, overlay restart, EOF/429 reconnect,
# authenticated retry, offline/online pause and CRLF frames. Node 22.17+; CI too.
# No OBS process is launched or certified.
npm install --prefix /tmp/tiktok-chromium --no-audit --no-fund playwright-core@1.66.1 @sparticuz/chromium@158.0.1
TIKTOK_CHROMIUM_PATH=/tmp/tiktok-chromium/node_modules python3 -m unittest -v tests.test_chromium_regressions

# Deterministic proxy resolver differential/fuzz checks; no nginx required.
python3 -m unittest -v tests.test_proxy_fuzz

# Real client -> nginx proxy1 -> nginx proxy2 -> dashboard integration.
# Also covers duplicate XFF fields and native IPv6 ::1 fail-closed fallback.
# Requires loopback source aliases; skips when no nginx binary is found/configured.
TIKTOK_NGINX_BINARY=/usr/sbin/nginx python3 -m unittest -v tests.test_proxy_integration.TestRealNginxProxyIntegration
```

GitHub Actions'daki `test-and-validate` job'u izole jsdom ve gerçek Chromium kurarak browser regresyonlarını, Ubuntu nginx kurarak da aynı hedefli proxy sınıfını çalıştırır; env değişkenleri verilmediğinde local test discovery'nin mevcut skip davranışı korunur.

Production remains on TikTokLive 5.0.8 / pyee 11.0.0. TikTokLive 7.0.1 requires pyee 13.0.1, while TouchPortal-API 1.7.10 still imports `ExecutorEventEmitter` from the pyee root export removed in pyee 13. TikTokLive 6.5.3 accepts pyee 11 but removes `TikTokLive.types`, so it is not a drop-in upgrade either. The v7 probe must not be treated as full plugin v7 certification. Browser tests use a temporary SQLite database and never require the real `data/stream_data.db`.
