# Claude Credits CLI

**Un agent de code dans le terminal pour utiliser les crédits API inclus avec Claude Max, Ultra et Team.**

[Documentation complète](https://aglingael.github.io/claude-credits-cli/) · [Code source](https://github.com/aglingael/claude-credits-cli)

Claude Credits CLI peut parcourir un projet, lire et modifier des fichiers, lancer
des commandes et échanger avec l'utilisateur dans une interface plein écran. Il utilise le
**Claude Agent SDK** avec une clé API d'une organisation Claude Console.
Projet indépendant d'Anthropic. Compatible avec macOS, Linux et Windows dans un
terminal prenant en charge Textual.

Les crédits sont inclus dans les forfaits éligibles : il faut les activer dans
les paramètres de facturation Claude et créer une clé API dans l'organisation
Console liée. L'outil fonctionne aussi avec des crédits API achetés.
Il reprend les outils de l'Agent SDK, mais son interface ne reproduit pas
toutes les commandes, tous les raccourcis et toutes les intégrations de Claude Code.

La connexion directe à claude.ai n'est pas proposée : elle utilise les limites
de l'abonnement et non les crédits API inclus. Pour dépenser ces crédits avec
l'Agent SDK, Anthropic demande une clé API de l'organisation Console liée.

## Installation

L'Agent SDK est installé automatiquement avec le paquet. Il n'est pas nécessaire
d'installer le CLI `claude` séparément. Pour les crédits API inclus avec
Claude Max/Ultra/Team, il faut d'abord les activer et créer une clé API dans la
[Claude Console](https://platform.claude.com/settings/keys). Ces crédits
couvrent l'Agent SDK, mais pas les sessions du CLI Claude Code.

### Avec `uv`

```bash
uv tool install git+https://github.com/aglingael/claude-credits-cli.git
claude-credits auth login
claude-credits
```

`uv` installe les dépendances dans un environnement isolé et place `claude-credits`
dans le répertoire de commandes utilisateur. Si la commande est introuvable,
exécuter `uv tool update-shell` puis rouvrir le terminal.

### Avec `pipx`

```bash
pipx install git+https://github.com/aglingael/claude-credits-cli.git
claude-credits auth login
claude-credits
```

Si `ANTHROPIC_API_KEY` est déjà définie, l'étape `auth login` est facultative.
La variable est utilisée automatiquement et a priorité sur la clé du coffre.

Pour tester sans installation permanente :

```bash
uvx --from git+https://github.com/aglingael/claude-credits-cli.git claude-credits
```

`claude-credits auth login` propose de saisir une clé existante ou d'ouvrir
Claude Console pour en créer une. Dans les deux cas, la clé est ensuite demandée
avec saisie masquée et enregistrée dans le coffre du système (Trousseau macOS,
Credential Locker Windows, ou
Secret Service si disponible sous Linux). La clé n'est pas inscrite dans un
fichier de configuration en clair. `claude-credits auth status` vérifie sa
présence, et `claude-credits auth logout` la supprime. On peut aussi utiliser la
variable d'environnement `ANTHROPIC_API_KEY`, qui a priorité sur le coffre.
Si aucun coffre compatible n'est disponible, utiliser cette variable.
Au premier lancement de `claude-credits`, la saisie masquée est proposée
automatiquement si aucune clé n'est configurée. Sans coffre compatible, la clé
reste valable uniquement pour le processus en cours.

## Utilisation

```bash
claude-credits
claude-credits --starting-balance-usd 50
claude-credits --sessions
claude-credits resume
claude-credits resume ID_DE_SESSION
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

## Aide

`claude-credits --help` affiche toutes les options de lancement.
Dans l'interface, `/help` affiche les commandes interactives ;
`claude-credits auth --help` affiche les commandes de gestion de la clé API.

Une sélection du texte affiché avec la souris est copiée au presse-papiers.
Sur macOS, la copie utilise aussi `pbcopy`.

Le solde restant est une estimation locale si un montant de départ est fourni.
Le solde réel des crédits est affiché dans la facturation Claude Console.

## Développement

Depuis un clone local :

```bash
uv venv
uv pip install -e .
.venv/bin/python -m unittest discover -s tests
```
