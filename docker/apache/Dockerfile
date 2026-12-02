# syntax=docker/dockerfile:1

# ------------------------------------------------------------
# base: Apache + Shibboleth + PHP — everything the production image needs.
# Node and Composer are build tools: they live in 'build-tools' below, so
# they (and their bundled npm packages) never reach production.
# ------------------------------------------------------------
FROM docker.io/library/debian:trixie-20261123 AS base

LABEL maintainer="Johan von Boer <johan.von.boer@umu.se>"
LABEL description="Debian Apache + Shibboleth + PHP (Sury) + Node, for VISP webserver/router/auth layer"

ENV DEBIAN_FRONTEND=noninteractive

# Add Sury PHP repository for up-to-date PHP
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      ca-certificates lsb-release apt-transport-https wget gnupg && \
    wget -O /etc/apt/trusted.gpg.d/php.gpg https://packages.sury.org/php/apt.gpg && \
    echo "deb https://packages.sury.org/php/ $(lsb_release -sc) main" > /etc/apt/sources.list.d/php.list

# Install system deps + Apache + Shibboleth + PHP.
# 'upgrade' first: 'install' only fetches current versions of the packages it
# names, so libc6, liblzma5, util-linux etc. from the base image would stay as
# old as its date tag. With it, './visp.py build apache --no-cache' is fully
# patched whatever the FROM date is. (Without --no-cache the cached layer is
# reused and nothing is fetched.)
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
      git curl gnupg iputils-ping nano \
      libapache2-mod-shib ntpsec openssl \
      apache2 \
      php8.4 libapache2-mod-php8.4 php8.4-cli \
      php8.4-mbstring php8.4-zip php8.4-xml php8.4-pgsql php8.4-curl php8.4-mongodb \
      lsb-release wget tini && \
    rm -rf /var/lib/apt/lists/*

# Enable required Apache modules (including PHP)
# remoteip: resolve real client IP from X-Forwarded-For (behind nginx/Traefik)
RUN a2enmod php8.4 proxy proxy_http ssl headers rewrite proxy_wstunnel remoteip substitute

ENV APACHE_RUN_USER=www-data
ENV APACHE_RUN_GROUP=www-data
ENV APACHE_PID_FILE=/var/run/apache2/apache2.pid
ENV APACHE_RUN_DIR=/var/run/apache2
ENV APACHE_LOCK_DIR=/var/lock/apache2
ENV APACHE_LOG_DIR=/var/log/apache2
ENV LANG=C

# log dir (permissions fix: directory should not be 0644)
RUN mkdir -p /var/log/api && chmod 0755 /var/log/api && chown -R www-data:www-data /var/log/api

# Increase PHP upload limits (default 2M/8M is far too small for audio files)
RUN echo "upload_max_filesize = 10240M\npost_max_size = 10240M\nmemory_limit = 512M" \
    > /etc/php/8.4/apache2/conf.d/99-visp-uploads.ini

# Tini as PID 1
ENTRYPOINT ["/usr/bin/tini", "--"]

EXPOSE 80 443


# ------------------------------------------------------------
# build-tools: base + Node.js 24 + Composer, for building the webclient
# (webclient-build) and for the dev image's watch build. Not in production.
# ------------------------------------------------------------
FROM base AS build-tools

RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    rm -rf /var/lib/apt/lists/*

RUN curl -sS https://getcomposer.org/installer | php -- --install-dir=/usr/local/bin --filename=composer --version=2.9.8


# ------------------------------------------------------------
# webclient-build: builds the Angular webclient once (prod artifact)
# Source: external/webclient/ (managed by visp.py deploy update)
# ------------------------------------------------------------
FROM build-tools AS webclient-build

# Angular configuration of the site (angular.json). visp.py passes the site's
# WEBCLIENT_BUILD_CONFIG from .env, defaulting to 'visp'.
ARG WEBCLIENT_CONFIG=visp

WORKDIR /webclient

# Copy local webclient source (single source of truth from external/)
COPY ./external/webclient/ /webclient/

RUN npm install --legacy-peer-deps --no-audit --no-fund

# Composer dependencies (for PHP api.php bundled in webclient)
RUN composer install --no-dev --prefer-dist --optimize-autoloader --no-interaction

RUN echo "Building webclient with configuration: ${WEBCLIENT_CONFIG}" && \
    npx ng build --configuration="${WEBCLIENT_CONFIG}" --output-path dist

# Put build output in a neutral path we can copy from
RUN mkdir -p /out && cp -r dist/* /out/


# ------------------------------------------------------------
# production: runtime image serving prebuilt /var/www/html via Apache
# ------------------------------------------------------------
FROM base AS production

# If you have Apache site confs / shibboleth configs, COPY them here:
# COPY ./docker/apache/sites-enabled/*.conf /etc/apache2/sites-enabled/
# COPY ./docker/apache/shibboleth/* /etc/shibboleth/

WORKDIR /var/www/html

# Copy prebuilt frontend artifacts (webclient SPA + index.php)
COPY --from=webclient-build /out/ /var/www/html/

# Copy PHP vendor dependencies (composer.json is at webclient root,
# api.php uses require __DIR__ . '/../vendor/autoload.php')
COPY --from=webclient-build /webclient/vendor/ /var/www/html/vendor/

# Start shibd + apache (no watcher)
CMD ["bash", "-lc", "/etc/init.d/shibd start -w 3600 && exec /usr/sbin/apache2 -DFOREGROUND"]


# ------------------------------------------------------------
# development: runtime image running watch build into /var/www/html
# ------------------------------------------------------------
FROM build-tools AS development

# NOTE:
# In dev, the local webclient repo is bind-mounted over /webclient,
# so the COPY below is only a fallback to make the image runnable standalone.

WORKDIR /webclient

# Copy local webclient source (same as prod, but will be overlaid by bind-mount in dev)
COPY ./external/webclient/ /webclient/

RUN npm install --legacy-peer-deps --no-audit --no-fund
RUN composer install --no-dev --prefer-dist --optimize-autoloader --no-interaction

WORKDIR /var/www/html

# Watch build in background, Apache in foreground
# (polling makes file watching reliable with bind mounts)
ENV CHOKIDAR_USEPOLLING=true
ENV CHOKIDAR_INTERVAL=250

CMD ["bash", "-lc", "/etc/init.d/shibd start -w 3600 && cd /webclient && npx ng build --configuration=visp.dev --output-path /var/www/html --watch --poll=2000 & exec /usr/sbin/apache2 -DFOREGROUND"]
