#!/usr/bin/env bash
# Manages the team's accounts on the server, based on server/team.txt.
#
#   sudo server/team.sh sync              create accounts for everyone in team.txt
#                                         (safe to run again; it also refreshes SSH keys)
#   sudo server/team.sh remove <github>   lock someone out of everything
#
# Each person gets a Linux login (SSH keys pulled from github.com/<username>.keys) and,
# once the services are running, a Windmill, MLflow, database and WeKnora login sharing one
# password. The password is written to ~/ACCOUNTS.txt in their home folder on the server.
# People whose ACCOUNTS.txt was made before WeKnora was added get a WeKnora login with their
# existing password, and a WeKnora line added to the file.
# Neo4j Browser (neo4j.<domain>) has one login for the whole team, "team" with
# NEO4J_TEAM_PASSWORD from .env (Rowan, 1 Dec 2026): sync makes it and adds it to everyone's
# ACCOUNTS.txt. Community edition can't give each person their own permissions, and the
# login can't be taken from one person alone: to shut someone out, change
# NEO4J_TEAM_PASSWORD in .env and run sync again (it updates the login and every file).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEAM_FILE="$REPO_DIR/server/team.txt"
# shellcheck source=server/windmill.sh
. "$REPO_DIR/server/windmill.sh"
# shellcheck source=server/weknora.sh
. "$REPO_DIR/server/weknora.sh"

if [[ $EUID -ne 0 ]]; then
	echo "Run this with sudo." >&2
	exit 1
fi
if [[ ! -f "$REPO_DIR/.env" ]]; then
	echo "No .env file in $REPO_DIR. Run server/setup.sh first." >&2
	exit 1
fi
set -a
# shellcheck source=/dev/null
. "$REPO_DIR/.env"
set +a

compose() { docker compose --project-directory "$REPO_DIR" "$@"; }

# GitHub usernames become Linux usernames, lower-cased. Windmill doesn't allow hyphens in
# usernames, so there they become underscores.
linux_name() { tr '[:upper:]' '[:lower:]' <<<"$1"; }
windmill_name() { tr '-' '_' <<<"$1"; }

new_password() { openssl rand -base64 18 | tr '+/' '-_'; }

services_running() {
	local service
	for service in postgres windmill-server mlflow; do
		[[ "$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q "$service" 2>/dev/null)" 2>/dev/null)" == healthy ]] || return 1
	done
}

windmill_ready() { # Windmill is running AND server/windmill.sh configure has set it up
	WM_TOKEN="${WINDMILL_ADMIN_TOKEN:-}"
	[[ -n "$WM_TOKEN" ]] || return 1
	[[ "$(wm_call POST /workspaces/exists "{\"id\": \"$WM_WORKSPACE\"}" 2>/dev/null)" == "true" ]]
}

set_db_login() { # user password
	compose exec -T postgres psql -q -v ON_ERROR_STOP=1 -U postgres -d dhr \
		-v u="$1" -v p="$2" <<-'SQL'
		SELECT format('CREATE ROLE %I LOGIN IN ROLE team', :'u')
		WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'u') \gexec
		SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', :'u', :'p') \gexec
		SELECT format('ALTER ROLE %I SET role = %L', :'u', 'team') \gexec
		SQL
}

set_windmill_login() { # user password github-name is-admin
	WM_TOKEN="${WINDMILL_ADMIN_TOKEN:-}"
	[[ -n "$WM_TOKEN" ]] || {
		echo "  No WINDMILL_ADMIN_TOKEN in .env yet; run: sudo $REPO_DIR/server/windmill.sh configure" >&2
		return 1
	}
	wm_set_user "$(windmill_name "$1")" "$2" "$4" "$3"
}

set_mlflow_login() { # user password is-admin
	compose exec -T -e MLFLOW_TRACKING_USERNAME=admin -e MLFLOW_TRACKING_PASSWORD="$MLFLOW_ADMIN_PASSWORD" \
		mlflow python - "$1" "$2" "$3" <<-'PY'
		import sys
		from mlflow.exceptions import MlflowException
		from mlflow.server.auth.client import AuthServiceClient
		user, password, is_admin = sys.argv[1], sys.argv[2], sys.argv[3] == "yes"
		client = AuthServiceClient("http://localhost:5000")
		try:
		    client.create_user(user, password)
		except MlflowException:
		    client.update_user_password(user, password)
		client.update_user_admin(user, is_admin)
		PY
}

create_app_logins() { # user github-name is-admin
	local user=$1 gh=$2 admin=$3 home="/home/$1" password
	password=$(new_password)
	set_db_login "$user" "$password"
	set_windmill_login "$user" "$password" "$gh" "$admin"
	set_mlflow_login "$user" "$password" "$admin"

	cat >"$home/ACCOUNTS.txt" <<-EOF
		Your logins for the DHR project server (one password for all of them):

		  Password:  $password

		  Windmill:  https://windmill.$DOMAIN
		             log in with the email $(wm_user_email "$(windmill_name "$user")")
		             (just a login name; nothing is ever sent to it)
		  MLflow:    https://mlflow.$DOMAIN     username: $user
		  Database:  database "dhr" on port 5432, username: $user
		             On the server, just type: psql
		             From your laptop, use an SSH tunnel (see the README).
	EOF
	printf '127.0.0.1:5432:dhr:%s:%s\nlocalhost:5432:dhr:%s:%s\n' "$user" "$password" "$user" "$password" >"$home/.pgpass"
	if ! grep -q 'PGDATABASE=dhr' "$home/.bashrc" 2>/dev/null; then
		printf '\n# DHR project database\nexport PGHOST=127.0.0.1 PGDATABASE=dhr\n' >>"$home/.bashrc"
	fi
	chown "$user:$user" "$home/ACCOUNTS.txt" "$home/.pgpass" "$home/.bashrc"
	chmod 600 "$home/ACCOUNTS.txt" "$home/.pgpass"
	echo "  $user: Windmill, MLflow and database logins created (password in /home/$user/ACCOUNTS.txt)"
}

# Gives someone a WeKnora login with the password already in their ACCOUNTS.txt, and adds
# it to the file. Does nothing if the file already lists WeKnora.
add_weknora_login() { # user
	local user=$1 file="/home/$1/ACCOUNTS.txt" shared password result
	grep -q '^  WeKnora:' "$file" && return 0
	shared=$(awk '$1 == "Password:" {print $2; exit}' "$file")
	if [[ -z "$shared" ]]; then
		echo "  $user: no password found in $file, so no WeKnora login." >&2
		return 0
	fi
	password=$(wk_password "$shared")
	result=$(wk_create_login "$user" "$password")
	case "$result" in
	created) ;;
	exists)
		echo "  $user: already has a WeKnora login (made by hand?), so $file is left alone." >&2
		return 0
		;;
	*)
		echo "  $user: couldn't make a WeKnora login: $result" >&2
		return 0
		;;
	esac
	{
		printf '  WeKnora:   https://weknora.%s\n' "$DOMAIN"
		printf '             log in with the same email as Windmill\n'
		if [[ "$password" != "$shared" ]]; then
			printf '             password: %s (WeKnora needs a number and a letter in it)\n' "$password"
		fi
	} >>"$file"
	echo "  $user: WeKnora login created (in /home/$user/ACCOUNTS.txt)"
}

graph_running() {
	[[ "$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q weknora-neo4j 2>/dev/null)" 2>/dev/null)" == healthy ]]
}

# cypher-shell inside weknora-neo4j, as the given login. The password is the first line of
# standard input and the statements follow it, so no password appears in the process list
# (teammates with server logins can read that).
graph_shell() { # cypher-shell arguments...
	compose exec -T weknora-neo4j bash -c \
		'IFS= read -r NEO4J_PASSWORD; export NEO4J_PASSWORD; exec cypher-shell -a bolt://localhost:7687 "$@"' \
		_ "$@"
}

# Makes the shared "team" Neo4j login, or resets its password to NEO4J_TEAM_PASSWORD when it
# has changed. Uses the neo4j admin login (WEKNORA_GRAPH_PASSWORD).
ensure_graph_login() {
	if printf '%s\nRETURN 1;\n' "$NEO4J_TEAM_PASSWORD" | graph_shell -u team &>/dev/null; then
		return 0
	fi
	printf "%s\n:param pw => '%s'\nDROP USER team IF EXISTS;\nCREATE USER team SET PLAINTEXT PASSWORD \$pw CHANGE NOT REQUIRED;\n" \
		"$WEKNORA_GRAPH_PASSWORD" "$NEO4J_TEAM_PASSWORD" | graph_shell -u neo4j -d system >/dev/null || return 1
	printf '%s\nRETURN 1;\n' "$NEO4J_TEAM_PASSWORD" | graph_shell -u team &>/dev/null || return 1
	echo "Neo4j Browser: the shared team login is ready."
}

# Writes the shared Neo4j login into someone's ACCOUNTS.txt, replacing any older copy (so a
# changed password reaches everyone).
add_graph_login() { # user
	local file="/home/$1/ACCOUNTS.txt"
	sed -i '/^  Neo4j:/,+2d' "$file"
	{
		printf '  Neo4j:     https://neo4j.%s   (opens ready to connect; asks once per browser)\n' "$DOMAIN"
		printf '             username: team   password: %s\n' "$NEO4J_TEAM_PASSWORD"
		printf '             (one login shared by the whole team)\n'
	} >>"$file"
}

sync_team() {
	local gh role user keys admin app_logins=yes weknora_logins=yes graph_logins=yes admins_with_keys=0
	if ! wk_running; then
		weknora_logins=no
		echo "WeKnora isn't running yet, so no WeKnora logins this time."
	fi
	if [[ -z "${NEO4J_TEAM_PASSWORD:-}" ]]; then
		graph_logins=no
		echo "No NEO4J_TEAM_PASSWORD in .env yet (server/weknora.sh env makes it), so no Neo4j login."
	elif ! graph_running; then
		graph_logins=no
		echo "Neo4j isn't running yet, so no Neo4j login this time."
	elif ! ensure_graph_login; then
		graph_logins=no
		echo "Couldn't make the Neo4j team login (see above); everyone else's logins are unaffected." >&2
	fi
	if ! services_running; then
		app_logins=no
		echo "Services aren't running yet, so only SSH logins will be set up this time."
	elif ! windmill_ready; then
		app_logins=no
		echo "Windmill isn't set up yet (server/windmill.sh configure), so only SSH logins this time."
	fi

	# team.txt is read on file descriptor 3 so the docker commands below can't swallow it.
	while read -r gh role _ <&3; do
		[[ -z "${gh:-}" || "$gh" == \#* ]] && continue
		user=$(linux_name "$gh")
		admin=no
		[[ "${role:-}" == admin ]] && admin=yes

		if [[ ! "$user" =~ ^[a-z][a-z0-9-]{0,31}$ ]]; then
			echo "  Skipping $gh: can't be used as a Linux username." >&2
			continue
		fi
		if ! keys=$(curl -fsS --max-time 20 "https://github.com/$gh.keys"); then
			echo "  Skipping $gh: couldn't fetch their keys from GitHub (is the username right?)." >&2
			continue
		fi
		if [[ -z "$keys" ]]; then
			echo "  Skipping $gh: no SSH keys on their GitHub account. They can add one at https://github.com/settings/keys" >&2
			continue
		fi

		if ! id "$user" &>/dev/null; then
			useradd --create-home --shell /bin/bash --comment "GitHub $gh" "$user"
			echo "  $user: SSH login created"
		fi
		usermod --unlock --expiredate '' "$user" 2>/dev/null || true
		install -d -m 700 -o "$user" -g "$user" "/home/$user/.ssh"
		printf '%s\n' "$keys" >"/home/$user/.ssh/authorized_keys"
		chown "$user:$user" "/home/$user/.ssh/authorized_keys"
		chmod 600 "/home/$user/.ssh/authorized_keys"

		if [[ $admin == yes ]]; then
			usermod -aG sudo,docker "$user"
			echo "$user ALL=(ALL) NOPASSWD:ALL" >"/etc/sudoers.d/90-dhr-$user"
			chmod 440 "/etc/sudoers.d/90-dhr-$user"
			admins_with_keys=$((admins_with_keys + 1))
		else
			gpasswd -d "$user" docker &>/dev/null || true
			gpasswd -d "$user" sudo &>/dev/null || true
			rm -f "/etc/sudoers.d/90-dhr-$user"
		fi

		if [[ $app_logins == yes && ! -f "/home/$user/ACCOUNTS.txt" ]]; then
			create_app_logins "$user" "$gh" "$admin"
		fi
		if [[ $weknora_logins == yes && -f "/home/$user/ACCOUNTS.txt" ]]; then
			add_weknora_login "$user"
		fi
		if [[ $graph_logins == yes && -f "/home/$user/ACCOUNTS.txt" ]]; then
			add_graph_login "$user"
		fi
	done 3<"$TEAM_FILE"

	if [[ $admins_with_keys -eq 0 ]]; then
		echo "No admin in team.txt has SSH keys on GitHub. Add your key to GitHub before continuing." >&2
		return 1
	fi
}

remove_member() {
	local user
	user=$(linux_name "$1")
	if id "$user" &>/dev/null; then
		usermod --lock --expiredate 1 "$user"
		rm -f "/home/$user/.ssh/authorized_keys" "/etc/sudoers.d/90-dhr-$user"
		gpasswd -d "$user" docker &>/dev/null || true
		gpasswd -d "$user" sudo &>/dev/null || true
		pkill -KILL -u "$user" 2>/dev/null || true
	fi
	if services_running; then
		compose exec -T postgres psql -q -U postgres -d dhr -v u="$user" <<-'SQL' || true
			SELECT format('ALTER ROLE %I NOLOGIN', :'u')
			WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'u') \gexec
			SQL
		WM_TOKEN="${WINDMILL_ADMIN_TOKEN:-}"
		[[ -n "$WM_TOKEN" ]] && wm_disable_user "$(windmill_name "$user")"
		wk_disable_login "$user"
		compose exec -T -e MLFLOW_TRACKING_USERNAME=admin -e MLFLOW_TRACKING_PASSWORD="$MLFLOW_ADMIN_PASSWORD" mlflow \
			python -c "import sys; from mlflow.server.auth.client import AuthServiceClient as C; C('http://localhost:5000').delete_user(sys.argv[1])" "$user" &>/dev/null || true
	fi
	echo "$user has been locked out. Their home folder and anything they made is kept."
}

case "${1:-}" in
sync) sync_team ;;
remove)
	[[ -n "${2:-}" ]] || { echo "Usage: $0 remove <github-username>" >&2; exit 1; }
	remove_member "$2"
	;;
*)
	echo "Usage: $0 sync | remove <github-username>" >&2
	exit 1
	;;
esac
