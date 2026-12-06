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

# Sprawdzenie obecności wpisów w lockerless.com (bez ujawniania wartości)
multigit vault doctor

# Uruchomienie planfile z krótkotrwałą dzierżawą kluczy (15–300 s)
multigit planfile --providers github,gitlab,onedev,gitea,jira --ticket PLF-123 \
  -- sync onedev --direction from

# Listowanie repozytoriów z wybranego providera
multigit repos list --provider github --org multigit-com
multigit repos list --provider gitlab
multigit repos list --provider gitea
```

## Testy

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests -v
```
