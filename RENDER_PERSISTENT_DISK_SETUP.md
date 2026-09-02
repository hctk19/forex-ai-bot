# Render Kalıcı Disk Kurulumu

Kod, `/var/data` bağlandığında bütün ana durum dosyalarını otomatik olarak bu
dizinde tutar. PostgreSQL geçici olarak ulaşılamaz olsa bile işlem günlüğü,
cooldown, breakout watch, OpenAI kullanım kaydı ve dört saatlik sinyal-yok
penceresi kaybolmaz.

Render servisinde bir kez şu ayar yapılmalıdır:

1. **Disks → Add Disk**
2. Name: `forex-ai-state`
3. Mount path: `/var/data`
4. Size: `1 GB`
5. Environment:
   - `V2_STATE_DIR=/var/data`
   - `V2_PERSISTENT_STORAGE=true`
6. Deploy/restart.

Doğru açılış logu:

`PERSISTENT_STATE_AUTO_CONFIGURED ... state_dir=/var/data`

ve ardından:

`PERSISTENCE_STATUS ... persistent=true`

`persistent=false` görülürse disk bağlı değildir; yalnız environment değerini
`true` yapmak fiziksel disk yerine geçmez.
