# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Đỗ Việt Anh · MSSV: 2A202603973 · Máy đo: AMD Ryzen (Family 25 Model 80), 8 lõi (os.cpu_count), Windows 11, Python 3.13.12 (từ `results/baseline.json` → `meta`).

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** Theo `submission/slo.json` (giữ nguyên `ttft_p95_ms: 800`, `availability: 0.99`, `window_days: 30`), tôi theo dõi hai SLI:

- **Availability (tỷ lệ request thành công)**: tỉ lệ request nhận mã trạng thái thành công trong cửa sổ 30 ngày, đối chiếu với SLO 0.99 (99%). Đây là SLI hướng người dùng trực tiếp nhất — nếu gateway trả lỗi (503/500/timeout) thì dù tail latency có tốt, trải nghiệm vẫn thất bại.
- **Latency — TTFT p95**: thời gian từ lúc gửi request đến khi nhận token đầu tiên (p95 trong 30 ngày ≤ 800 ms). Với dịch vụ streaming, đây là đại lượng quyết định cảm giác "phản hồi tức thì" của người dùng.

Vì sao tách TTFT và TPOT thay vì chỉ đo tổng thời gian:

- **TTFT** chịu ảnh hưởng của hàng đợi (queueing), prefill prompt, retry/backoff khi upstream lỗi — tức là của *hệ thống phục vụ request*. Người dùng streaming "cảm nhận" độ trễ chủ yếu qua thời gian chờ token đầu tiên; quá 800 ms đã thấy là chậm.
- **TPOT** (thời gian mỗi token khi decode) phản ánh tốc độ decode của model/infra sau khi stream đã bắt đầu. Tổng thời gian sinh câu trả lời còn bị chi phối bởi số token, tức `max_tokens` — một câu trả lời dài hoàn toàn có thể tổng thời gian lớn trong khi hệ thống không hề chậm. Nếu gộp chung một SLI "tổng thời gian", ta sẽ vừa đo độ trễ hệ thống, vừa đo độ dài câu trả lời của người dùng, khiến SLO không còn nghĩa hệ thống. Tách riêng giúp mỗi SLI gán cho đúng nhóm sở hữu (TTFT → gateway/queueing; TPOT → model serving) và có hành động khác nhau.

**A2.** Tính lại từ `results/baseline.requests.jsonl`: lọc `status == 200`, sort `ttft_ms`, lấy p95. Kết quả:

- Số request thành công: n = 137 (khớp `requests: 137` trong `results/baseline.json`).
- p95 TTFT (nearest-rank) = **175.1 ms** — khớp chính xác `results/baseline.json` (`ttft_ms.p95 = 175.1`), p50 = 124.8 cũng khớp.

Hàm `pct` trong `vlab/gateway.py:41-45` dùng chỉ số nearest-rank: `s[min(len(s)-1, int(q*len(s)))]`, tức phần tử thứ `int(0.95 × 137) = 130` (0-index) của mảng đã sort. Nếu tính bằng nội suy tuyến tính kiểu numpy (`index = 0.95 × (137-1) = 129.2`, nội suy giữa phần tử 129 và 130) thì được **170.5 ms** — lệch nhẹ so với 175.1 ms của harness. Tôi giữ con số của harness (nearest-rank) để mọi so sánh trước/sau trong báo cáo nhất quán với một công thức.

**A3.** Với `availability = 0.99`, `window_days = 30`: error budget = 1 − 0.99 = **1%**.

- Theo **thời gian**: 30 × 24 × 60 = 43.200 phút trong 30 ngày ⇒ 43.200 × 0.01 = **432 phút downtime cho phép** (7,2 giờ trong 30 ngày).
- Theo **request** (thực tế hơn cho dịch vụ LLM vì lỗi thường là theo-request, không downtime cả cửa sổ): ở tốc độ 300 req/phút, tổng request 30 ngày = 300 × 43.200 = 12.960.000 request ⇒ 12.960.000 × 0.01 = **129.600 request lỗi cho phép** trong 30 ngày.

Nhận xét: 432 phút nghe có vẻ nhiều, nhưng theo đơn vị request thì mỗi 100 request chỉ được hỏng 1 — nếu các lỗi tập trung (burst outage), budget có thể cháy trong vài phút, nên cần cảnh báo burn-rate (Phần E) thay vì chỉ nhìn điểm cuối cửa sổ.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook:

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 153.3 ms / 1.0 | 0.0 / — / 1.0 | 0.8519 / 192.9 ms / 1.0 |
| + retry 429/502/503/504, max_attempts=3, backoff full-jitter cap 0.5 s | 0.9565 / 162.7 ms / 1.246 | 0.0 / — / 0.261 | 0.8519 / 219.1 ms / 1.173 |
| + circuit breaker (threshold 8, reset 2 s) | 1.0 / 183.8 ms / 1.29 | 0.0 / — / ~0.26 | 0.8519 (bằng starter — 11 request ăn `breaker_open`) |
| + fallback-small (bản cuối, `results/chaos.json`) | **1.0 / 183.1 ms / 1.29** | **1.0 / 136.6 ms / 1.406** (fallback_share 1.0) | 0.8519 / 212.9 ms / 1.728 |

Đối chiếu ngưỡng RUBRIC: `errors.success_rate` 1.0 ≥ 0.97 ✓; `outage.success_rate` 1.0 ≥ 0.95 ✓; amplification cả hai ≤ 1.406 ≤ 1.6 ✓.

**B2.** Retry chỉ các status lỗi tạm thời (transient): **429, 502, 503, 504** (`is_retryable` trong `submission/policy.py`).

- 429: provider chủ động nói "quá tải/quota, thử lại sau" kèm `retry-after` — retry có ý nghĩa.
- 502/503/504: lỗi upstream/hạ tầng có thể tự hồi phục trong vài trăm ms — retry với backoff thường thành công (kịch bản `errors` với 20% lỗi 503 nhảy từ 0.7681 lên 1.0 chứng minh).
- Không retry **400/401/403/404** (lỗi client): request không bao giờ thành công khi lặp lại — payload sai, key sai, model không tồn tại (provider trả 400 cho model lạ, `vlab/provider.py:151`). Retry chỉ đốt thêm quota, tăng amplification mà không đổi kết quả. 500 cũng không retry trong bản này vì bản chất mơ hồ (bug deterministic hay lỗi tạm thời), giữ bảo thủ để tránh khuếch đại.

**B3.** Hai cấu hình đo trực tiếp ở kịch bản `ratelimit`:

| Cấu hình | success | good_rate | p95 TTFT | SLO 800 ms |
|---|---|---|---|---|
| Cap backoff 0.5 s (bản cuối, `results/chaos.json`) | 0.8519 | 0.8519 | **212.9 ms** | ✓ giữ |
| Honour `retry-after` đầy đủ (`results/honour-retry-after/chaos.json`) | **1.0** | 0.8148 | **4062.6 ms** (p99 6056) | ✗ vỡ |

Cơ chế: provider trả 429 kèm `retry-after ≥ 1 s` (`vlab/provider.py:162`, token bucket ITPM cần ~1 s refill). Khi tôn trọng đủ, mọi request cuối cùng cũng vào được → success 1.0, nhưng những request phải chờ 1–5 s trước token đầu tiên đẩy p95 TTFT lên ~4 s — vỡ SLO 800 ms và kéo good_rate xuống 0.8148. Khi cap 0.5 s, một request gặp 429 có tối đa 4 lần thử mỗi model (1 lần đầu + 3 retry) — tổng có thể tới 8 call nếu rơi qua fallback; thường hết lượt và trả 429/503 cho client (success 0.8519 < SLO 99%), nhưng p95 TTFT giữ 212.9 ms.

Lựa chọn của tôi: **cap 0.5 s** — ưu tiên giữ TTFT SLO vì (1) đây là dịch vụ streaming CSKH, để client chờ 4 s trước token đầu tiên là trải nghiệm tệ hơn một lỗi rõ ràng client có thể tự xử lý; (2) cách đúng để giảm 429 là giảm nhu cầu ở tầng admission (per-tenant limit, Phần C) chứ không phải bắt client chờ server.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Chọn `tenant_rate_per_s = 10`, `tenant_burst = 12` từ capacity đo được ở Phần D:

- Capacity thực của provider: mỗi decode slot giữ nguyên request từ khi nhận tới khi stream xong ~0.12 s TTFT + 32 token × 8 ms TPOT ≈ 0.376 s, `main-large` có 6 slot ⇒ ~6/0.376 ≈ **16 req/s** toàn hệ thống.
- Kịch bản fairness tổng tải 35 req/s (noisy 30 + shop 5) ⇒ thừa nhận nhiều hơn ~16 req/s là chỉ tạo hàng đợi. Bucket 10 req/s vẫn giữ `shop` 5 req/s thoải mái trong hạn mức, trong khi cắt `noisy` xuống ~1/3 nhu cầu — ai nói trước được phục vụ trước, công bằng theo tỷ lệ.
- `burst = 12`: đủ để hấp thụ burst ngắn của Poisson arrival ở tải chuẩn 8 req/s (không 429 oan — burst 8 trước đây làm 3 request baseline bị từ chối), nhưng đủ nhỏ để `noisy` không "nạp đầy pháo" chiếm hết 6 slot rồi mới nhả ra gây shop phải chờ — đo thấy shop p95 ở fairness 265.7 ms với burst 12, nhưng 850–1157 ms khi burst 15–20 (các lần thử fairness trung gian).

**C2.** Trả 503 sớm tốt hơn xếp hàng — số đo:

| Cấu hình | shop good / p95 | noisy good | ramp goodput@28 |
|---|---|---|---|
| starter, không shed (`results/before/fairness.json`) | 0.111 / 9927 ms | 0.056 | — |
| chỉ bucket, không shed, inflight 120 | 0.944 / 918 ms | 0.256 | 3.17 |
| bucket 10/12 + shed `max_inflight` 8 (`results/fairness.json`) | **0.917 / 266 ms** | 0.341 | **16.33** (`results/ramp.csv`) |

Cơ chế: `should_shed` trả 503 khi `inflight > max_inflight (8)`, tức khi số request đang trong gateway vượt số decode slot của provider (6 của main-large + biên cho fallback). Không shed, request dư thừa xếp hàng ở `p.slots[model]` (provider) — hàng đợi phình theo định luật Little (L = λ·W), p95 TTFT lên 3–10 s, mọi request — kể cả của tenant ngoan — đều vỡ SLO. Shed sớm, request bị từ chối trả lời trong <1 ms, client retry được ngay; các request được thừa nhận luôn có slot trống → shop p95 giữ 265.7 ms ở fairness và 153.8–372.4 ms ở mọi bậc ramp. Đổi 503 cho vài phần trăm request để mua p95 thấp cho toàn bộ phần còn lại — đúng vai trò admission control.

Lưu ý thiết kế: tôi **không** shed theo `recent_p95_ttft_ms` vì tín hiệu đó đo gộp mọi tenant — một tenant ồn ào có thể đẩy p95 chung vượt 800 ms và shed cả tenant trong sạch (đã thử, shop tụt good_rate 0.11 khi bật). Công bằng xử lý ở tầng bucket (C1), shed chỉ xử lý tổng tải.

**C3.** Token bucket khi có nhiều replica và bản production:

- Nhiều replica gateway: mỗi tiến trình giữ bucket riêng trong RAM ⇒ tenant thật được nhân N lần hạn mức (N replica). Bản production cần giới hạn **tập trung**: Redis + Lua script nguyên tử (đọc tokens, refill theo thời gian, trừ, ghi — tất cả trong một script, không race giữa replica), hoặc các managed limiters (Envoy rate limit service). Đánh đổi: thêm một hop mạng và một điểm phụ thuộc, nên bucket RAM giữ lại làm lớp bảo vệ tức thời (burst clamp) còn Redis là nguồn sự thật.
- Giới hạn theo **token** chứ không theo request: request 10 token đầu vào và request 100K token đầu vào không cùng chi phí — provider giới hạn ITPM đúng theo token (`vlab/provider.py:35`). Bucket nên nạp/trừ theo số token dự kiến của prompt (khai báo `max_tokens`, đếm `n_in`), hoàn token khi request kết thúc ít hơn dự kiến. Kèm theo: shared quota theo tenant + trọng số ưu tiên, và response 429 kèm `retry-after` tính từ thời điểm refill để client backoff đúng.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối (knee) và goodput theo offered (`results/ramp.csv`, `results/ramp_meta.json`; "trước" là `results/before/ramp.csv`):

| offered (req/s) | goodput trước / p95 | goodput sau / p95 |
|---|---|---|
| 4 | 3.50 / 152 ms | 3.50 / 154 ms |
| 8 | 6.33 / 185 ms | 6.33 / 188 ms |
| 12 | 11.83 / 386 ms | 11.33 / 288 ms |
| 16 | **17.17 / 743 ms** | 15.67 / 328 ms |
| 20 | 7.17 / 1453 ms | 15.50 / 358 ms |
| 24 | 8.33 / 2971 ms | 15.67 / 363 ms |
| 28 | 3.00 / 4987 ms | **16.33 / 372 ms** |

- Trước: knee ở **16 req/s** (bậc đầu `good_rate` < 0.99) — trên knee goodput sụp đổ (28 req/s chỉ còn 3.0 goodput, p95 ~5 s): overload collapse, hàng đợi provider phình vô hạn.
- Sau: goodput phẳng ~15.5–16.3 từ 20 req/s trở lên và p95 giữ dưới 400 ms ở mọi bậc. Knee (theo định nghĩa `good_rate < availability = 0.99`) dịch sớm về 12 vì admission control chủ động 503/429 phần thừa — đây là hành vi mong muốn: hệ thống phục vụ nhanh và đầy đủ phần capacity ~16 req/s, từ chối phần dư ngay lập tức thay vì cho cả hai chậm lại. Goodput bậc 28 = 16.33 = 100% `max_goodput_rps` (16.33) ≥ 80% ngưỡng rubric ✓.

**D2.** Kiểm Little's law `L = λ·W`:

- W (thời gian trong hệ thống) xấp xỉ tổng thời gian một request giữ tài nguyên provider: TTFT 0.12 s + 32 token × 0.008 s TPOT ≈ **0.376 s** (slot `main-large` giữ request suốt stream, `vlab/provider.py:166`).
- Capacity lý thuyết = slots/W = 6/0.376 ≈ **16 req/s** với `main-large`. Đo thực tế: goodput hội tụ ~15.5–16.3 req/s và knee trước khi shed ở 16 req/s — khớp dự đoán (sai lệch < 5% do biến thiên Poisson và token count).
- Ở bậc ổn định (bậc 12): goodput thực tế λ = 11.33 req/s (`results/ramp.csv`), p50 TTFT ≈ 147.6 ms + decode 31 token × 8 ms ≈ 0.25 s ⇒ W ≈ 0.40 s ⇒ L = λ·W ≈ 4.5 < 6 slot — hàng đợi gần như không tồn tại, còn dư slot; xác nhận admission control giữ hệ thống ở vùng tải thấp, không tích tụ hàng đợi.

**D3.** Số replica cho 60 req/s:

- Mỗi replica gateway + provider `main-large` phục vụ ~**16 req/s** (D2), do gateway đã chủ động shed phần thừa nên mỗi cụm chạy ổn định ở điểm này.
- 60/16 ≈ 3.75 ⇒ cần **4 replica** (mỗi replica: 1 instance gateway + 1 provider `main-large`, hoặc gateway shard 1:1 với pool provider). Nếu chấp nhận dùng `fallback-small` cho phần traffic phụ (67 req/s/slot-pool tính từ 12/(0.05+32×0.004) — xem Phần B), có thể giữ `main-large` cho ~60 req/s ưu tiên và dồn phần dư sang fallback; nhưng giả định an toàn là mọi traffic đều cần model chính.
- Giả định: (1) load balancer chia đều theo request, không affinity phiên; (2) mỗi replica độc lập về CPU (mock provider dùng CPU thật); (3) giữ headroom ~25% cho peak/redeploy ⇒ sẽ chạy 5 replica trong thực tế (60 req/s ÷ 16 = 3.75, ×1.25 headroom ≈ 4.7); (4) token bucket per-tenant cần tập trung hoá khi scale ngang (C3), nếu không hạn mức bị nhân theo số replica.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ba luật burn-rate (Multiwindow, Multi-Burn-Rate Alerting — Google SRE ch.5) trong `submission/alerts.json`; burn rate = tỷ lệ lỗi hiện tại / error budget (1%), luật chỉ bắn khi vượt ngưỡng ở **cả** cửa sổ dài và cửa sổ ngắn:

| Rule | Cửa sổ dài / ngắn | Ngưỡng burn | Ý nghĩa của ngưỡng theo % budget |
|---|---|---|---|
| `fast-burn-page-1h` (page) | 60 / 5 phút | **14.4** | Burn 14.4× = lỗi 14.4% của traffic trong 1 h; nếu đốt đều ở tốc độ này, 1 h tiêu 14.4 × (1/720) ≈ **2% budget 30 ngày** — budget cạn sau 720/14.4 = **50 giờ (~2 ngày)**. |
| `slow-burn-page-6h` (page) | 360 / 30 phút | **6.0** | Burn 6× = lỗi 6% của traffic trong 6 h; 6 h tiêu 6 × (6/720) = **5% budget** — cạn sau 720/6 = **120 giờ (5 ngày)**. |
| `chronic-ticket-1d` (ticket) | 1440 / 240 phút | **1.5** | Burn 1.5× = lỗi 1.5% của traffic; nếu kéo dài, 1 ngày tiêu 1.5 × (24/720) = **5% budget** — cạn sau 720/1.5 = **480 giờ (20 ngày)**. Quá chậm để page, quá nhanh để bỏ qua → ticket điều tra nền lỗi tăng mạn tính. |

Cửa sổ ngắn (5/30/240 phút) là điều kiện xác nhận: sự cố phải *đang diễn ra* ở thời điểm gần nhất, tránh page vì vết cháy cũ trong cửa sổ dài đã hồi phục. Kết quả replay 30 ngày (`results/alerts.json`): fast_burn page ✓, slow_burn page ✓, chronic ticket ✓ không page ✓, blip không page ✓, noise_pages = 0 ✓.

**E2.** Runbook — cảnh báo `fast-burn-page-1h` (page nhanh):

1. **Xác nhận không phải false alarm (≤ 5 phút):** mở dashboard SLI (availability + TTFT p95, cửa sổ 5m). So burn rate 1h hiện tại với 14.4. Kiểm tra giới hạn: lỗi tập trung vào một tenant/status code/model nào không (`app.tenant`, `http.response.status_code`, `gen_ai.response.model` trên traces)?
2. **Định hướng (≤ 5 phút):**
   - Lỗi 5xx/502 từ provider → khả năng upstream sự cố: chạy `curl provider /healthz`, xem dashboards provider error rate và decode-slot usage.
   - 429 tăng đột biến → tenant/bucket cấu hình sai hoặc client retry storm: xem phân bố 429 theo tenant.
   - TTFT vỡ kèm lỗi → overload: xem inflight, offered vs goodput.
3. **Hành động giảm thiểu ngay (theo thứ tự ít rủi ro trước):**
   - Upstream lỗi → bật failover đã có sẵn (breaker + fallback-small đang hoạt động; kiểm tra `fallback_share`); nếu model phụ cũng lỗi, bật maintenance page / giảm admission (`max_inflight` giảm còn 4–6) để bảo vệ phần khách còn phục vụ được.
   - Overload → giảm `max_inflight`, siết `tenant_rate_per_s` (admission control đã đo ở Phần C: shed sớm giữ p95 265.7 ms ở fairness, 153.8–372.4 ms ở ramp).
   - Retry storm → kiểm tra `mean_attempts`; nếu client đang retry dữ dội, trả 429 + `retry-after` dài hơn để backoff.
4. **Kiểm chứng phục hồi:** burn rate 1h tụt dưới 14.4 và p95 TTFT về < 800 ms trong 2 cửa sổ liên tiếp; thông báo trong kênh incident.
5. **Sau sự cố:** đóng incident, mở ticket postmortem trong 48 h, đề xuất sửa gốc rễ (Phần E3 là mẫu).

Số đo tham chiếu trong replay: fast_burn 0.25 lỗi trong 60 phút (25× budget) được page; runbook này giả định người trả lời có quyền sửa CONFIG của gateway và truy cập dashboards/traces.

**E3.** Postmortem — sự cố `fast_burn` (replay 30 ngày, bắt đầu phút 7800 = ngày 5 lúc 10:00, kéo dài 60 phút; số liệu từ `results/alerts.json`):

- **Tóm tắt:** Trong 60 phút, dịch vụ trả lỗi cho 25% request (25× error budget), tiêu **4.66%** budget 30 ngày. Cảnh báo `fast-burn-page-1h` bắn sau **34 phút** (cửa sổ ngắn 5 phút phủ đủ và burn 1h vượt 14.4 ngay khi phần cháy tích lũy đủ). Người dùng CSKH nhận 5xx hoặc phản hồi chậm.
- **Tác động:** 25% request thất bại trong 1 h tại giờ cao điểm (traffic ~300 req/phút ban ngày nên tác động lớn hơn giờ thấp điểm); không mất dữ liệu.
- **Nguyên nhân (giả định hợp lý cho kịch bản sự cố 25% lỗi — không có trace chi tiết trong replay):** một lỗi hạ tầng upstream khiến provider trả 5xx cho ~1/4 call. Trong lab, kịch bản tương đương là `chaos/errors` (20% 503): số đo cho thấy retry + backoff cứu được phần lớn (success 0.768 → 1.0), nghĩa là nếu lỗi *tạm thời* thì tầng resilience đã che; sự cố này tiêu 25% budget thật ⇒ khả năng cao là lỗi kéo dài hoặc toàn phần (tương tự `chaos/outage`), lúc đó giá trị nằm ở breaker + fallback + admission control (outage: success 0% → 100%, `results/chaos.json`).
- **Điều đã hoạt động tốt:** cảnh báo page đúng sự cố và không có false page ngoài sự cố (noise_pages = 0); breaker + backoff full-jitter giữ amplification ≤ 1.406 (không retry storm); shed sớm giữ p95 TTFT của request được phục vụ ~154–372 ms (`results/ramp.csv`) thay vì 3–10 s khi xếp hàng.
- **Điều cần cải thiện:** (1) độ trễ phát hiện 34 phút là do cửa sổ dài 60 phút phải tích đủ phần lỗi — một luật phụ 30m/5m burn 6.0 (cửa sổ dài ngắn hơn nên tích đủ phần lỗi nhanh hơn; blip 3 phút thì 3/30 × 30 = 3× burn < 6 nên vẫn không gây noise) có thể giảm độ trễ phát hiện cho sự cố cực cao; (2) người dùng cuối nhìn thấy lỗi thay vì thông báo "hệ thống bận" — cần trang status + thông điệp retry; (3) chưa có auto-mitigation theo burn rate — hôm nay phải bật tay.
- **Hành động theo dõi:** thêm luật burn-rate phụ ngắn hơn (owner: SRE, 1 tuần); client SDK mặc định backoff + jitter khi thấy 5xx (owner: SDK, 2 tuần); review SPOF upstream model chính (owner: platform, 1 tháng).
- **Bài học:** retry chỉ cứu lỗi tạm thời; với lỗi kéo dài, giá trị nằm ở circuit breaker + fallback + admission control — cùng một sự cố dạng outage, success_rate từ 0% (starter) lên 100% (fallback) trong `results/chaos.json`.

## Ghi chú dùng AI

Tôi dùng Claude Code (Anthropic) để giải thích khái niệm (retry/backoff, circuit breaker, token bucket, load shedding, burn-rate alerting, định luật Little), đọc lỗi kiểm tra và góp ý cấu trúc câu chữ. Ý tưởng cấu hình ban đầu có AI góp ý, nhưng tôi tự quyết định và kiểm chứng toàn bộ: mọi số liệu trong báo cáo đều đối chiếu trực tiếp với tệp do `lab.py` sinh trong `results/` (nhiều chỗ AI nháp đã sai số — 177.9 vs 175.1 ms, p50/p95 ở D2, công thức % budget ở E1 — và tôi đã phát hiện, tính lại và sửa bằng tay), các cấu hình (`max_attempts`, cap backoff, `tenant_rate_per_s`/`tenant_burst`, `max_inflight`, ngưỡng 14.4/6/1.5) được tôi chọn qua nhiều lần chạy đo và đối chiếu ngưỡng rubric, và tôi đã chạy lại `py lab.py all` cùng `py -m labkit` trên bản cuối trước khi nộp.
