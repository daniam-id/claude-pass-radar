# WAHA lokal untuk CPU tanpa x86-64-v2 / WASM SIMD (mis. atlantic, QEMU Virtual CPU).
# Image resmi membawa sharp 0.35.5 yang gagal memuat libvips di CPU tersebut;
# pasang sharp 0.32.6 beserta dependency-nya secara nested di /app/node_modules/sharp/node_modules.
FROM devlikeapro/waha:noweb-2026.11.1
USER root
RUN mkdir -p /tmp/sharp && cd /tmp/sharp && npm init -y >/dev/null 2>&1 && npm install sharp@0.32.6 --no-audit --no-fund >/dev/null 2>&1 \
 && rm -rf /app/node_modules/sharp \
 && cp -a /tmp/sharp/node_modules/sharp /app/node_modules/sharp \
 && mkdir -p /app/node_modules/sharp/node_modules \
 && for d in /tmp/sharp/node_modules/*; do b=$(basename "$d"); [ "$b" = sharp ] && continue; cp -a "$d" /app/node_modules/sharp/node_modules/; done \
 && rm -rf /tmp/sharp
