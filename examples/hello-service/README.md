# hello-service — sample workload

A minimal proof that the phone-as-VPS runs real containers persistently:
nginx (arm64) serving `site/index.html`, published on VM port **8023**,
`restart: unless-stopped` so it comes back after VM/phone restarts.

## Deploy (from the host Mac, phone already set up per the runbook)

```sh
export ADB="$HOME/Library/Android/sdk/platform-tools/adb"   # or find-adb.sh
"$ADB" forward tcp:8022 tcp:8022
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'mkdir -p ~/pixel-hello/site'
scp -P 8022 -i ~/.ssh/id_ed25519_pixel docker-compose.yml droid@127.0.0.1:~/pixel-hello/
scp -P 8022 -i ~/.ssh/id_ed25519_pixel site/index.html droid@127.0.0.1:~/pixel-hello/site/
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'cd ~/pixel-hello && docker compose up -d'
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'docker ps; curl -s http://127.0.0.1:8023/ | head -3'
```

## Reach it in a browser on the host

1. On the phone: Terminal app gear → **Port control** → enable **8023**.
2. On the host: `"$ADB" forward tcp:8023 tcp:8023`
3. Open http://127.0.0.1:8023/

Edit `site/index.html` and `docker compose up -d` to redeploy. Replace this
service with your own Compose stack the same way (`~/pixel-hello` is just a
suggested working directory inside the VM).
