FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=Asia/Kolkata
RUN ln -sf /usr/share/zoneinfo/Asia/Kolkata /etc/localtime && echo "Asia/Kolkata" > /etc/timezone

RUN rm /etc/dpkg/dpkg.cfg.d/excludes
RUN apt-get update && \ 
    dpkg -l | grep ^ii | cut -d' ' -f3 | xargs apt-get install -y --reinstall && \
    rm -rf /var/lib/apt/lists/*

# 1. Install dependencies and ensure certificates are trusted
RUN apt-get update && apt-get install -y \
    net-tools procps curl wget ca-certificates gnupg \
    apache2 openssh-server build-essential nano htop vim \
    software-properties-common python3-dev stress iputils-ping \
    speedtest-cli sudo apt-utils screen \
    wireguard-tools iproute2 mysql-client jq \
    php php-mysql libapache2-mod-php && \
    update-ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# 1b. mongosh — MongoDB CLI for the learner service (mongo.tomweb.in)
RUN curl -fsSL https://www.mongodb.org/static/pgp/server-8.0.asc | \
        gpg -o /usr/share/keyrings/mongodb-server-8.0.gpg --dearmor && \
    echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-8.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/8.0 multiverse" \
        > /etc/apt/sources.list.d/mongodb-org-8.0.list && \
    apt-get update && apt-get install -y mongodb-mongosh && \
    rm -rf /var/lib/apt/lists/* /etc/apt/sources.list.d/mongodb-org-8.0.list /usr/share/keyrings/mongodb-server-8.0.gpg

# 2. STABLE CODE-SERVER INSTALL (v4.95.3)
# We hardcode the version to prevent API failures and reduce network requests
RUN STABLE_VER="4.95.3" && \
    ARCH=$(dpkg --print-architecture) && \
    wget -O code-server.deb \
    "https://github.com/coder/code-server/releases/download/v${STABLE_VER}/code-server_${STABLE_VER}_${ARCH}.deb" && \
    dpkg -i code-server.deb && \
    rm code-server.deb

# --- PERMANENT BRANDING INJECTION ---
RUN LOGIN_PAGE=$(find /usr/lib/code-server -name "login.html" | head -n 1) && \
    if [ -n "$LOGIN_PAGE" ]; then \
        sed -i 's/{{WELCOME_TEXT}}/Welcome to TomCloud Lab/g' "$LOGIN_PAGE" && \
        CUSTOM_MSG="With great power, comes great responsibility. Check your lab dashboard for the password. Happy Learning ❤️🙌" && \
        sed -i "s|{{I18N_LOGIN_BELOW}} {{PASSWORD_MSG}}|$CUSTOM_MSG|g" "$LOGIN_PAGE"; \
    fi
    
# Copy the custom Apache welcome page
COPY ./Data/welcome.html /var/www/html/index.html

# Ensure Apache has permissions to read it
RUN chown -R www-data:www-data /var/www/html && chmod 644 /var/www/html/index.html

# Ensure Apache folder exists for linking
RUN mkdir -p /etc/apache2/sites-available /var/www/html

EXPOSE 8080

# Enable color prompt
RUN sed -i 's/#force_color_prompt=yes/force_color_prompt=yes/' /etc/skel/.bashrc

# 1. SSH Hardening: Key-only access
RUN sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config && \
    sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config && \
    sed -i 's/^#\?PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config && \
    # CRITICAL: Disable Keyboard Interactive (the hidden password prompt)
    sed -i 's/^#\?KbdInteractiveAuthentication.*/KbdInteractiveAuthentication no/' /etc/ssh/sshd_config && \
    sed -i 's/^#\?ChallengeResponseAuthentication.*/ChallengeResponseAuthentication no/' /etc/ssh/sshd_config && \
    # Ensure UsePAM is still yes (usually needed for session management), 
    # but the above lines will prevent PAM from asking for a password.
    sed -i 's/^#\?UsePAM.*/UsePAM yes/' /etc/ssh/sshd_config
    
RUN if [ -f /etc/apache2/mods-enabled/dir.conf ]; then \
    sed -ri 's/index.html index.cgi index.pl index.php index.xhtml index.htm/index.php index.cgi index.pl index.html index.xhtml index.htm/g' /etc/apache2/mods-enabled/dir.conf; \
    fi

RUN systemctl enable ssh
RUN mkdir -p /var/labsstorage /var/run/sshd /root/.ssh

WORKDIR /var/labsdata
COPY ./Data /var/labsdata
RUN chmod 755 /var/labsdata/config && chmod 644 /var/labsdata/config/*
RUN PHPV=$(php -r 'echo PHP_MAJOR_VERSION.".".PHP_MINOR_VERSION;' 2>/dev/null); \
    for sapi in apache2 cli; do d="/etc/php/${PHPV}/${sapi}/conf.d"; if [ -d "$d" ]; then printf 'date.timezone=Asia/Kolkata\nshort_open_tag=On\n' > "$d/99-labs.ini"; fi; done

# TomCloud Lab status-bar stats extension (CPU / memory / net I/O)
COPY ./code-extensions /var/labsdata/code-extensions

# Storage layout: /home is a symlink onto the per-account storage bind
# (/var/labsstorage, mounted by labsctl docker run). passwd homes like
# /home/<user> resolve onto the persistent volume, so user data and the
# SSH host identity in /var/labsstorage/.ssh_host survive redeploys.
RUN rm -rf /home && \
    mkdir -p /var/labsstorage/home /var/labsstorage/usr /var/labsstorage/cron && \
    ln -s /var/labsstorage/home /home

# Permissions and MOTD setup
RUN chmod +x /var/labsdata/scripts/* && \
    mkdir -p /etc/update-motd.d/ && \
    find /etc/update-motd.d/ -type f -exec chmod -x {} + || true && \
    cp /var/labsdata/motd/00-tom-welcome /etc/update-motd.d/ && \
    chmod +x /etc/update-motd.d/00-tom-welcome && \
    chmod -R 775 /var/labsstorage

# SSH host identity is created per-account at runtime: entry.sh generates
# once into /var/labsstorage/.ssh_host (persistent via the storage bind) and
# restores it to /etc/ssh on every start. No image bake — baked keys would
# share one fingerprint across tenants and rotate on rebuild.
EXPOSE 22
RUN update-rc.d dbus defaults

RUN chmod +x /var/labsdata/scripts/entry.sh
CMD ["/var/labsdata/scripts/entry.sh"]