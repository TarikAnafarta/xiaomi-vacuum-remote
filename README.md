# xiaomi-vacuum-remote

Xiaomi robot süpürgeyi (Pro2Vacuum / ijai) tarayıcıdan uzaktan kumanda gibi yönetmek için basit bir Flask paneli.

## Kurulum

```bash
cp .env.example .env 
docker compose up -d
```

Panel `http://localhost:5000` adresinde açılır.

## Docker olmadan

```bash
pip install -r requirements.txt
python app/app.py
```
