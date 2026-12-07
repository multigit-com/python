# [multigit](https://multigit.com) — Python CLI & SDK

Narzędzie CLI i biblioteka Python do zarządzania wieloma kontami i repozytoriami Git (**GitHub, GitLab, Gitea/Forgejo, OneDev, Bitbucket**) oraz uruchamiania **`planfile`** (z obsługą **GitHub, GitLab, OneDev, Jira, Linear**) z logowaniem przez **`personauth.com`** i krótkotrwałymi dzierżawami kluczy z **`lockerless.com`**.

## Instalacja

```bash
pip install -e .
```

## Logowanie (`personauth.com` — RFC 8628)

```bash
multigit auth login
multigit auth status
multigit auth logout
```

## Klucze i synchronizacja `planfile` (`lockerless.com`)

```bash
# Lista obsługiwanych platform i zmiennych środowiskowych
multigit vault providers

# Połączenie tokenu Lockerless przez jednorazowy link (share.open) lub token lk_svc_...
printf '%s\n' 'https://lockerless.com/s#lk_shr_...' | multigit vault connect-share --stdin
multigit vault status
multigit vault disconnect

# Sprawdzenie obecności wpisów w lockerless.com (bez ujawniania wartości)
multigit vault doctor

# Uruchomienie planfile z krótkotrwałą dzierżawą kluczy (15–300 s)
multigit planfile --providers github,gitlab,onedev,gitea,jira --ticket PLF-123 \
  -- sync onedev --direction from

# Listowanie i synchronizacja repozytoriów w strukturze [domain]/[org]/[project] (5 platform)
multigit repos list --provider github --org multigit-com
multigit repos list --provider gitlab
multigit repos list --provider gitea
multigit repos list --provider bitbucket --org my-workspace
multigit repos list --provider onedev --org subactor
multigit repos sync --provider gitlab --root ~/repos --dry-run

# Narzędzia układu katalogów [domain]/[org]/[project]
multigit workspace resolve https://gitlab.com/team/core.git --root ~/repos
multigit workspace clone git@gitlab.com:team/core.git --root ~/repos
multigit workspace scan --root ~/repos
multigit workspace status --root ~/repos --dirty-only
multigit workspace fetch --root ~/repos
multigit workspace pull --root ~/repos   # --ff-only, pomija dirty i aktywne lease'y
multigit workspace exec --root ~/repos --org multigit-com -- git status --short
multigit workspace migrate-plan --from-root ~/github --to-root ~/repos --org multigit-com
# Fail-closed migracja ze starszego układu <org>/<project> (blokuje aktywne worktree i .subactor/leases/*.json)
multigit workspace migrate --from-root ~/github --to-root ~/repos --org multigit-com --apply

# Inspekcja wersji i trasy Wellman URI Bus (plan->log)
multigit --version
multigit uri catalog

# Runner TellMesh `proc_ops` (ticket.create / pr.open / planfile.sync z dzierżawą Lockerless, bez merge)
multigit tellmesh-exec --print-config --device-id multigit-runner --root ~/repos
```

## Testy

Uruchamiaj bezpośrednio pliki testowe z `PYTHONPATH="src:."` (wywołanie `python3 -m unittest` umieszcza bieżący katalog przed `PYTHONPATH` i powoduje kolizję z historycznym skryptem `multigit.py` w katalogu głównym):

```bash
PYTHONPATH="src:." python3 tests/test_multigit.py -v
PYTHONPATH="src:." python3 tests/test_uribus_transparency.py -v
```
