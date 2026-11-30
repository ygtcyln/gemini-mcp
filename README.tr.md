# google-ai-studio-mcp

**Gemini API'nin bütün yetenekleri Claude ve diğer MCP istemcilerinde araç olarak:** metin, görsel (Nano Banana), sesli video (Gemini Omni), seslendirme ve özel sesler, müzik (Lyria), yazıya dökme, vektörler, karar modeli, Deep Research ve Antigravity ajanı.

[English README](README.md) · Lisans: Apache-2.0

```
Siz:    "Bu bisikletin 9:16 tanıtım videosunu yap, sonra 5 saniye uzat"
Claude: generate_video(...) → videos/bisiklet.mp4 → generate_video(previous_interaction_id=...) → tamam
```

## Yeni misiniz? Buradan başlayın

**Basitçe nedir?** Claude yazmakta ve düşünmekte çok iyidir, ama tek başına resim çizemez, video yapamaz, sesli konuşamaz. Google'ın Gemini'si bunları yapabilir. Bu proje, Claude'un Gemini'nin yeteneklerini kullanmasını sağlayan küçük bir "köprü" programıdır. Kurduktan sonra Claude'a normal cümlelerle istersiniz, örneğin *"sıcak bir kafenin kare bir resmini yap"*. Hazır dosya bilgisayarınızdaki bir klasöre kaydedilir.

**Neler isteyebilirim?**
- Resim üretme ve düzenleme ("arka planı beyaz yap", "bu logoyu kupaya koy")
- Sesli kısa videolar ve onları uzatma
- Yazıyı seslendirme (birçok ses ve dil)
- Fon müziği ya da tam şarkı
- Ses kaydındaki konuşmaları yazıya dökme
- Uzun internet araştırması raporları

**Neye ihtiyacım var?**
1. **Python** kurulu bir bilgisayar. Windows'ta [python.org](https://www.python.org/downloads/) adresinden indirin. Kurulumda **"Add Python to PATH"** kutusunu işaretleyin.
2. **Claude Desktop** uygulaması.
3. [Google AI Studio](https://aistudio.google.com/apikey)'dan ücretsiz alınan bir **Gemini API anahtarı**. Uzun, şifreye benzeyen bir koddur; kimseyle paylaşmayın.

**5 adımda kurulum (yaklaşık 10 dakika)**
1. Bu sayfada yeşil **Code** düğmesine, sonra **Download ZIP**'e tıklayın. ZIP'i örneğin `Belgeler\gemini-mcp` klasörüne çıkarın.
2. O klasörü açın, adres çubuğuna `cmd` yazıp Enter'a basın. Açılan pencerede `pip install -r requirements.txt` komutunu çalıştırın.
3. Claude Desktop'ta **Ayarlar → Geliştirici → Yapılandırmayı Düzenle** bölümünü açın. Aşağıdaki [Kurulum](#kurulum) bölümündeki kodu yapıştırın; `server.py` dosyasının gerçek yolunu ve anahtarınızı yazın.
4. Claude Desktop'ı tamamen kapatın (saat yanındaki simgeden de çıkın) ve yeniden açın.
5. Claude'a şunu yazın: *"gemini-mcp ile yeteneklerini listele."* Cevap geliyorsa kurulum tamam.

**Ücretli mi?** Resim, video, müzik, seslendirme ve araştırma raporu üretmek, anahtarınızın bağlı olduğu Google hesabından ücretlendirilir. Yazılı sorular ucuzdur. Claude pahalı işlerden önce size sorar. İstediğiniz zaman *"kullanım raporumu göster"* diyebilirsiniz. Kesin fatura Google AI Studio'da görünür.

**Bir sorun mu var?** En sık sebepler şunlardır: yapılandırmadaki dosya yolu yanlıştır, anahtar eksiktir ya da Claude tamamen kapatılıp açılmamıştır. Claude'a *"gemini-mcp ne hata verdi?"* diye sorun; hatalar düz cümlelerle yazılır.

## Neden bu sunucu?

- **Eksiksiz:** 25 araç, güncel Gemini serisinin tamamını kapsıyor: Gemini 4, Nano Banana 2.1, Omni 1.2 Flash, TTS 3.8, Lyria 3.5, Transcribe 3.5, Decision 1, Deep Research ve Antigravity.
- **Geleceğe hazır:**
  - `api_call` her Interactions API isteğini gönderebiliyor. Yarın çıkan bir model, kod değiştirmeden bugün kullanılabilir.
  - `check_updates` resmi sürüm notlarından yeni ve kaldırılan modelleri buluyor. Model erişimini ücretsiz yokluyor ve sunucunun yeni sürümünü haber veriyor.
  - `set_default_model` ile varsayılan model kod değiştirmeden değişir.
- **Maliyet güvenliği:**
  - Aynı ücretli istek 10 dakika içinde ikinci kez ücretlendirilmez. `force_new=true` ile bilerek yeniden üretebilirsiniz.
  - Ajanlar açık bir token bütçesi ister ve bu bütçenin üstünde de bir tavan vardır.
  - `usage_report` token kullanımını gösterir.
- **Az token:** Araçlar büyük veri yerine dosya yolu ve kısa özet döndürür. Uzun raporlar diske kaydedilir, yanıtta yalnızca bir önizleme gelir.
- **Beklemez:** Uzun işler arka planda çalışır. Araç en fazla yaklaşık 45 sn bekler; iş bitmediyse bir `job_id` döner.

## Araçlar

| Alan | Araçlar |
|---|---|
| Metin ve dosya | `gemini_chat` (Arama, URL, kod çalıştırma, Haritalar, JSON şeması, düşünme düzeyi, sohbet sürdürme) |
| Görsel | `generate_image` (üretme, düzenleme, 14 referans, çok turlu düzenleme, aramayla temellendirme, 512'den 4K'ya) |
| Video | `generate_video` (metinden/görselden, ilk ve son kare, düzenleme, 30 sn'ye kadar uzatma, 360p'den 4K'ya) |
| Ses | `text_to_speech` (çok konuşmacı, üslup, 130+ dil), `list_voices`, `design_voice` |
| Yazıya dökme | `transcribe_audio` (kelime zamanları, konuşmacı ayırma, özel kelime listesi) |
| Müzik | `generate_music` (30 sn klip veya tam şarkı, WAV, otomatik yedek model) |
| Ajan | `agent_run`, `agent_status`, `agent_cancel`, `agent_files` |
| Araştırma | `deep_research_start`, `deep_research_result` |
| Denetim ve arama | `decide` (kalibre evet/hayır, kalite kontrolü için ideal), `embed_texts` |
| İşler ve ham erişim | `check_job`, `api_call` |
| Bakım | `check_updates`, `set_default_model`, `usage_report`, `list_capabilities` |
| Doküman | `docs_search`, `docs_read`, `gemini_guide` |

## Kurulum

Gerekenler: Python 3.11 veya üstü ve [Google AI Studio](https://aistudio.google.com/apikey)'dan alınmış bir API anahtarı.

```bash
git clone https://github.com/ygtcyln/gemini-mcp.git
cd gemini-mcp
pip install -r requirements.txt
```

**Claude Desktop:** Ayarlar → Geliştirici → Yapılandırmayı Düzenle yolunu izleyip `claude_desktop_config.json` dosyasına aşağıdakini ekleyin. Sonra Claude'u tamamen kapatıp yeniden açın.

```json
{
  "mcpServers": {
    "gemini-mcp": {
      "command": "python",
      "args": ["C:/tam/yol/gemini-mcp/server.py"],
      "env": { "GEMINI_API_KEY": "anahtarınız" }
    }
  }
}
```

**Claude Code:**

```bash
claude mcp add gemini-mcp -e GEMINI_API_KEY=anahtariniz -- python /tam/yol/gemini-mcp/server.py
```

## Ayarlar

| Değişken | Varsayılan | Anlamı |
|---|---|---|
| `GEMINI_API_KEY` | (zorunlu) | API anahtarı |
| `GEMINI_OUTPUT_DIR` | `~/Documents/gemini-mcp/outputs` | Çıktı klasörü |
| `GEMINI_MCP_HOME` | depo klasörü | `models.json` ve `data/` (kullanım günlüğü, güncelleme raporu) burada tutulur |
| `GEMINI_AGENT_MAX_TOKENS` | `300000` | Ajan bütçesinin aşılamaz tavanı |
| `GEMINI_AUTO_CHECK` | `1` | `0` yapılırsa günlük otomatik güncelleme denetimi kapanır |
| `GEMINI_DEBUG` | `0` | `1` yapılırsa hatalarda ayrıntılı iz döner |

## Güncel kalmak

- **Modeller:** Asistanınıza "check_updates çalıştır" demeniz yeterli. Denetim ayrıca günde bir kez kendiliğinden çalışır. Yeni bir modele geçmek için: `set_default_model("text", "gemini-4-neon")`.
- **Sunucu:** `check_updates` GitHub'daki son sürümle karşılaştırır. Güncellemek için `git pull` yapıp istemciyi yeniden başlatın.

## Maliyet ve güvenlik

- Görsel, video, müzik, ses, Deep Research ve ajan kullanımı Google tarafından anahtarınıza **ücretlendirilir**.
- `agent_run` için `max_total_tokens` zorunludur. Ajan, Google'ın sunucusundaki bir ortamda çalışır ve **anahtarınızla başka Gemini çağrıları yapabilir**. Küçük bir bütçeyle başlayın (ör. 20000). Durdurmak için `agent_cancel` kullanın.
- API anahtarı yalnızca istemci yapılandırmasında veya `.env` dosyasında durur; çıktılara ve günlüklere yazılmaz.

## Geliştirme

```bash
pip install -e ".[dev]"
ruff check . && pytest -q      # tamamen çevrimdışı çalışır
```

## Destek ve katkı

Bu proje olduğu gibi, Apache-2.0 lisansıyla ücretsiz olarak paylaşılmaktadır. Nasıl tekrarlanacağı açıkça yazılmış hata bildirimlerini Issues bölümünde memnuniyetle karşılıyoruz. Özellik isteği, özel geliştirme ve birebir destek sunulmamaktadır. Pull request'ler yalnızca proje ekibine açıktır. API anahtarınızı asla bir issue'da paylaşmayın.

## Lisans

Apache-2.0 (bkz. [LICENSE](LICENSE), [NOTICE](NOTICE)). Bağımsız bir projedir, Google ile bağlantısı yoktur.
