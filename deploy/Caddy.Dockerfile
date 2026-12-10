FROM caddy:2.11.2-alpine
COPY deploy/Caddyfile /etc/caddy/Caddyfile
COPY --chmod=0755 deploy/caddy-start.sh /usr/local/bin/myflix-caddy
ENTRYPOINT ["/usr/local/bin/myflix-caddy"]
