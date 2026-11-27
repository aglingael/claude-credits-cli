# Claude API Chat

Interface terminal plein écran utilisant le **Claude Agent SDK** avec une clé API Anthropic.
Compatible avec macOS, Linux et Windows (dans un terminal prenant en charge Textual).

## Installation

L'Agent SDK est installé automatiquement avec le paquet. Il n'est pas nécessaire
d'installer le CLI `claude` séparément. Pour les crédits API inclus avec
Claude Max/Ultra/Team, il faut d'abord les activer et créer une clé API dans la
[Claude Console](https://platform.claude.com/settings/keys). Ces crédits
couvrent l'Agent SDK, mais pas les sessions du CLI Claude Code.

Depuis GitHub, sans publication sur PyPI :

```bash
uv tool install git+https://github.com/aglingael/claude-api-chat.git
claude-chat auth login
claude-chat
```

`uv` installe les dépendances dans un environnement isolé et place `claude-chat`
dans le répertoire de commandes utilisateur. Si la commande est introuvable,
exécuter `uv tool update-shell` puis rouvrir le terminal.

Avec `pipx`, l'équivalent est :

```bash
pipx install git+https://github.com/aglingael/claude-api-chat.git
claude-chat
```

Pour tester sans installation permanente :

```bash
uvx --from git+https://github.com/aglingael/claude-api-chat.git claude-chat
```

Depuis un clone local : `uv tool install .` ou `pipx install .`.

`claude-chat auth login` demande la clé avec saisie masquée et l'enregistre
dans le coffre du système (Trousseau macOS, Credential Locker Windows, ou
Secret Service si disponible sous Linux). La clé n'est pas inscrite dans un
fichier de configuration en clair. `claude-chat auth status` vérifie sa
présence, et `claude-chat auth logout` la supprime. On peut aussi utiliser la
variable d'environnement `ANTHROPIC_API_KEY`, qui a priorité sur le coffre.
Si aucun coffre compatible n'est disponible, utiliser cette variable.
Au premier lancement de `claude-chat`, la saisie masquée est proposée
automatiquement si aucune clé n'est configurée. Sans coffre compatible, la clé
reste valable uniquement pour le processus en cours.

## Utilisation

```bash
claude-chat
claude-chat --starting-balance-usd 50
claude-chat --sessions
claude-chat resume
claude-chat resume ID_DE_SESSION
```

L'interface plein écran affiche les réponses Markdown (titres, gras, italique,
code, listes et tableaux), les appels d'outils et le coût après chaque réponse.
La conversation défile avec Page précédente/Page suivante ou la souris.

Entrée envoie, Maj+Entrée ajoute une ligne. Si le terminal ne distingue pas
Maj+Entrée, Ctrl+O ajoute une ligne. Le bouton Envoyer et Ctrl+S fonctionnent
également. Flèche haut rappelle les messages saisis, flèche bas revient au
brouillon. F2 ouvre les sessions, Ctrl+C interrompt une réponse et Ctrl+Q quitte.
Le sélecteur de sessions parcourt tous les projets et leurs worktrees ; un bouton
permet de limiter la liste au projet courant et à ses worktrees.

Le mode `manual` est activé au démarrage : les actions qui demandent une
autorisation ouvrent une fenêtre de confirmation, et les questions de Claude
ouvrent un formulaire de réponse. `/mode acceptEdits`, `/mode auto`,
`/mode dontAsk` et `/mode plan` permettent de changer de comportement.
`--classic` utilise l'affichage simple dans le terminal courant.

Une sélection du texte affiché avec la souris est copiée au presse-papiers.
Sur macOS, la copie utilise aussi `pbcopy`.

Le solde restant est une estimation locale si un montant de départ est fourni.
Le solde réel des crédits est affiché dans la facturation Claude Console.

## Développement

```bash
uv venv
uv pip install -e .
python -m unittest discover -s tests
```
