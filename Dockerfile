# rConfig V8 Core - Docker Image
FROM node:22.23.5-bookworm-slim AS frontend
WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --include=dev

COPY . .
RUN npm run build && test -s public/build/manifest.json

# Non-privileged, reproducibly built F02 read-only Linux helper.
FROM debian:trixie-slim AS f02-digest-builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*
COPY tools/f02/linux/f02_safe_digest.c /tmp/f02_safe_digest.c
RUN mkdir -p /opt/rconfig-f02 \
    && cc -std=c11 -O2 -Wall -Wextra -Werror /tmp/f02_safe_digest.c \
        -lcrypto -o /opt/rconfig-f02/f02_safe_digest

FROM php:8.4.28-apache-trixie

# Set user ID for www-data to 1000
RUN usermod -u 1000 www-data

# The upstream PHP image includes PHPIZE_DEPS and this build needs additional
# headers. Keep the original non-development manual packages, Core runtime
# tools, and the actual shared-library dependencies of PHP after compilation.
# Do not retain the toolchain or an interactive OS text editor in production.
RUN set -eux; \
    savedAptMark="$(apt-mark showmanual | awk '{ name = $0; sub(/:.*/, "", name); if (name !~ /-dev$/ && name !~ /^(autoconf|dpkg-dev|gcc(-[0-9]+)?|g\+\+(-[0-9]+)?|cpp(-[0-9]+)?|make|pkg-config|pkgconf|pkgconf-bin|re2c)$/) print $0 }')"; \
    test -n "$savedAptMark"; \
    runtimeDeps="zip unzip redis-server supervisor cron git netcat-openbsd snmp openssl libssl3t64 file"; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --with-new-pkgs; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        $runtimeDeps libpng-dev libjpeg-dev libfreetype6-dev libzip-dev \
        libldap-dev libgmp-dev libicu-dev libsnmp-dev; \
    docker-php-ext-configure gd --with-freetype --with-jpeg; \
    docker-php-ext-install gd zip pdo_mysql pcntl snmp ldap gmp intl; \
    pecl install redis-6.3.0; \
    docker-php-ext-enable redis; \
    apt-mark auto '.*' > /dev/null; \
    apt-mark manual $savedAptMark $runtimeDeps > /dev/null; \
    find /usr/local -type f -executable -exec ldd '{}' ';' 2>/dev/null \
        | awk '/=>/ { so = $(NF-1); if (index(so, "/usr/local/") == 1) next; gsub("^/(usr/)?", "", so); printf "*%s\n", so }' \
        | sort -u \
        | xargs -r dpkg-query --search \
        | awk 'sub(":$", "", $1) { print $1 }' \
        | sort -u \
        | xargs -r apt-mark manual; \
    apt-get purge -y --auto-remove -o APT::AutoRemove::RecommendsImportant=false; \
    dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package}\n' \
        | awk '$1 == "ii" { name = $2; sub(/:.*/, "", name); if (name ~ /-dev$/ || name ~ /^(autoconf|dpkg-dev|gcc(-[0-9]+)?|g\+\+(-[0-9]+)?|cpp(-[0-9]+)?|make|pkg-config|pkgconf|pkgconf-bin|re2c|vim|vim-common|vim-runtime)$/) { print "Unexpected runtime package: " $2; bad = 1 } } END { exit bad ? 1 : 0 }'; \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' apache2)" ge '2.4.72-1~deb13u1'; \
    php -r 'foreach (["gd","zip","pdo_mysql","pdo_sqlite","pcntl","snmp","ldap","gmp","intl","redis","openssl"] as $name) { if (!extension_loaded($name)) { fwrite(STDERR,"Missing PHP extension: ".$name.PHP_EOL); exit(1); } }'; \
    for tool in apache2 redis-server redis-cli supervisord cron git nc snmpwalk openssl zip unzip file; do command -v "$tool" > /dev/null; done; \
    rm -rf /var/lib/apt/lists/* /tmp/pear

RUN a2enmod rewrite && apache2ctl -t

# Configure Apache to use Laravel's public directory
RUN echo "DocumentRoot /var/www/html/rconfig/public" > /etc/apache2/sites-available/000-default.conf \
    && echo "<Directory /var/www/html/rconfig/public>" >> /etc/apache2/sites-available/000-default.conf \
    && echo "    AllowOverride All" >> /etc/apache2/sites-available/000-default.conf \
    && echo "    Require all granted" >> /etc/apache2/sites-available/000-default.conf \
    && echo "</Directory>" >> /etc/apache2/sites-available/000-default.conf

# Install Composer
COPY --from=composer:2.8 /usr/bin/composer /usr/bin/composer

WORKDIR /var/www/html/rconfig

# Dependency layer: only invalidated when composer files change
COPY composer.json composer.lock ./
RUN COMPOSER_ALLOW_SUPERUSER=1 composer install --no-dev --no-scripts --no-autoloader --prefer-dist --no-interaction

# Application source and fresh Vite output
COPY . .
RUN for template in default.yml ios-ssh-enable.yml ios-ssh-noenable.yml ios-telnet-enable.yml ios-telnet-noenable.yml; do \
        path="storage/app/rconfig/templates/$template"; \
        if [ ! -f "$path" ] || [ ! -s "$path" ]; then \
            echo "Required Core template is missing or empty: $path" >&2; \
            exit 1; \
        fi; \
    done
COPY --from=frontend /app/public/build/ ./public/build/

# Installed but inert until the F02 scheduled runner is explicitly wired and enabled.
# This binary only returns private descriptor/hash evidence; never SUCCESS.
COPY --from=f02-digest-builder --chown=root:root --chmod=0755 \
    /opt/rconfig-f02/f02_safe_digest /usr/local/libexec/rconfig-f02-safe-digest

RUN mkdir -p bootstrap/cache \
    && COMPOSER_ALLOW_SUPERUSER=1 composer check-platform-reqs --no-dev \
    && COMPOSER_ALLOW_SUPERUSER=1 composer dump-autoload --optimize --no-dev

# Copy service configuration files
COPY docker/supervisord.conf /etc/supervisor/supervisord.conf
COPY docker/redis.conf /etc/redis/rconfig-redis.conf

# PHP settings: keep function arguments (passwords) out of exception traces (RCO-2055)
COPY --chown=root:root --chmod=0644 docker/php-security.ini /usr/local/etc/php/conf.d/zz-rconfig-security.ini

# Entrypoint
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# Create log and runtime directories
RUN mkdir -p /var/log /var/run/supervisor /var/run/redis /var/lib/redis \
    && chown -R www-data:www-data /var/log \
    && chown -R redis:redis /var/run/redis /var/lib/redis

# Set up permissions for storage and cache
RUN mkdir -p storage/app/public \
        storage/app/rconfig/backups \
        storage/app/rconfig/data \
        storage/app/rconfig/exports \
        storage/app/rconfig/reports \
        storage/files/uploads \
        storage/framework/cache/data \
        storage/framework/sessions \
        storage/framework/views \
        storage/logs \
    && chown -R www-data:www-data /var/www/html/rconfig/storage /var/www/html/rconfig/bootstrap/cache \
    && chmod -R 775 /var/www/html/rconfig/storage/framework /var/www/html/rconfig/storage/logs /var/www/html/rconfig/bootstrap/cache \
    && chmod 775 /var/www/html/rconfig/storage
# Note: the chmod above deliberately targets framework/logs/cache rather than
# recursing over all of storage/. storage/app/rconfig/data holds downloaded
# device configs, which carry device secrets and are kept non world readable by
# FileOperations. A recursive chmod here would undo that on every build.

# The config data directory ships at whatever mode the checkout carries, which
# is world traversable. FileOperations creates the directories beneath it at
# 0750, so stored configs were never exposed, but the root of that tree should
# not be an exception to the rule. Set here so both the image and the skeleton
# below carry it, which covers the named volume path as well as the bind mount.
RUN chmod 750 /var/www/html/rconfig/storage/app/rconfig/data

# Snapshot the pristine storage tree. A bind mounted storage/ masks everything
# the image ships, so the entrypoint restores missing paths from this copy. It
# lives outside the mount point, which is what keeps it visible. Taken after the
# ownership and mode work above so the skeleton carries the same modes.
RUN mkdir -p /usr/local/share/rconfig \
    && cp -a /var/www/html/rconfig/storage /usr/local/share/rconfig/storage-skeleton

# Marks the runtime as containerised. rconfig:clear-all keys off this to skip
# the bare-metal supervisor/systemctl restarts (which need sudo) and to manage
# storage permissions the container way. Kept low in the file so it does not
# invalidate the apt and composer layers above it.
# Optional staging role launcher. The existing Core ENTRYPOINT/CMD remain unchanged.
# This script is inert until a separate Compose role explicitly selects it.
COPY --chown=root:root --chmod=0755 docker/staging/role-entrypoint.sh /usr/local/bin/staging-role-entrypoint.sh

# Inert, non-root staging bootstrap preflight; default Core ENTRYPOINT and CMD remain unchanged.
COPY --chown=root:root --chmod=0755 docker/staging/bootstrap-container-entrypoint.sh /usr/local/bin/staging-bootstrap-container-entrypoint.sh

# Preserve the stock listeners unless the reviewed production HTTPS role
# explicitly sets the Apache define. In that case HTTP is loopback-only.
RUN command -v openssl >/dev/null && test -f /usr/lib/apache2/modules/mod_ssl.so \
    && { printf '<IfDefine !RCONFIG_DIRECT_TLS>\n'; cat /etc/apache2/ports.conf; \
      printf '\n</IfDefine>\n<IfDefine RCONFIG_DIRECT_TLS>\nListen 127.0.0.1:80\nListen 8443 https\n</IfDefine>\n'; \
    } > /tmp/rconfig-ports.conf \
    && install -o root -g root -m 0644 /tmp/rconfig-ports.conf /etc/apache2/ports.conf \
    && rm /tmp/rconfig-ports.conf

ENV IS_DOCKER=true

ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}"

EXPOSE 80

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/supervisor/supervisord.conf"]
