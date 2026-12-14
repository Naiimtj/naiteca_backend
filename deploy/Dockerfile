FROM nginx:stable-alpine

RUN rm -f /etc/nginx/conf.d/default.conf \
    && mkdir -p /etc/nginx/snippets

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY api-proxy.conf /etc/nginx/snippets/api-proxy.conf

RUN nginx -t
