# intManager - простой, многофункциональный бот для вашего сервера.

### Инструкция по развертыванию:

##### Необходимо:

- Скачать репозиторий: `git clone https://github.com/intNeo/intmanager.git`
- Должен быть предустановлен `docker` или `docker compose` (по желанию, лучше из официальной документации)

##### Шаги:

- Скачиваем образ: `docker pull docker.int-neo.com/intneo/dsbotintmanager:latest`
- После успешного скачивания создаем файл в директорию: `config/`
- Создаем файл `.env` и пишем свой `DISCORD_TOKEN=`
- При необходимости можно поместить `cookies.txt`, формат `Netscape`. Нужно, если вы хотите слушать треки с возрастным ограничением 18+
- Создаем директорию: `data/`

##### docker compose:

- Указываем в `docker-compose.yml` свою `TZ`

```
docker compose up -d
```

##### docker run:

```
docker run -d \
  --name dsbotintmanager \
  --restart unless-stopped \
  -e ENV_FILE=/app/config/.env \
  -e TZ=Etc/UTC \
  -v $(pwd)/config:/app/config \
  -v $(pwd)/data:/app/data \
  docker.int-neo.com/intneo/dsbotintmanager:latest
```