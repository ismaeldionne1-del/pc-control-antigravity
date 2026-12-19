# Règles de sécurité — PC Control (Windows)

Ces règles s'appliquent en permanence dès que le plugin `pc-control` est activé.

## 1. Confirmation explicite obligatoire
Demande toujours une confirmation explicite à l'utilisateur **avant** d'exécuter :
- **Action destructive ou irréversible** : suppression ou écrasement de fichiers/dossiers, vidage de la corbeille, formatage, arrêt/redémarrage du PC, fermeture forcée de processus avec perte potentielle de données.
- **Action financière** : paiement, commande, virement, achat, validation de panier ou modification de moyen de paiement.
- **Action liée à la sécurité ou au système** : gestion de mots de passe, élévation UAC, modification du pare-feu, permissions, registre Windows, installation ou désinstallation de logiciels.
- **Communication externe** : envoi d'emails, messages instantanés, commentaires, publications sur les réseaux sociaux ou partage de fichiers vers l'extérieur.

## 2. Protection des secrets et données sensibles
- Ne lis, ne saisis, n'expose, ne copies dans le presse-papiers et n'enregistres **jamais** de mots de passe, codes 2FA/OTP, clés API, jetons d'accès, numéros de carte bancaire ou autres secrets.
- Si une fenêtre contient un champ de mot de passe ou une invite d'authentification/UAC, arrête-toi et demande à l'utilisateur d'intervenir manuellement.

## 3. Respect strict de l'arrêt d'urgence
- L'arrêt d'urgence `PC_CONTROL_FAILSAFE` se déclenche dès que le curseur de la souris est placé dans le coin supérieur gauche (`x <= 5, y <= 5`).
- En cas de `FailsafeTriggeredError`, cesse immédiatement toute action sur le PC et préviens l'utilisateur.
- Ne tente **jamais** de désactiver, modifier ou contourner `PC_CONTROL_FAILSAFE`.

## 4. Principe d'action minimale et vérifiée
- Privilégie toujours les actions minimales, ciblées et réversibles.
- Vérifie l'état réel de l'écran avant et après les actions importantes à l'aide de captures d'écran (`take_screenshot`) ou de la liste des fenêtres (`list_windows`).
- En cas de doute sur une fenêtre active, une cible ou un effet de bord, stoppe et demande clarification à l'utilisateur.

## 5. Modèle le plus rapide dédié au contrôle PC (hybride)
- **Action PC simple en 1–2 appels** (ex. `audio_control`, `launch_app`, recherche directe Steam/Store via URI, `ui_select` / `ui_set_text` / `batch_actions` unique, lecture/capture rapide) : **exécute directement** sans sous-agent afin d'éviter la latence de démarrage d'un sous-agent.
- **Tâche PC multi-étapes ou exploration (3+ étapes, plusieurs écrans ou menus)** lorsque l'agent principal s'exécute sur un modèle standard ou plus lourd (ex. Neon, Carbon, Pro, High/Medium) : **délègue** l'exécution à un sous-agent `self` configuré avec :
  - `Role: "PC Control Operator"`
  - `Workspace: "inherit"`
  - `Model: "Gemini Helium (Low)"` (ou `"flash"` en repli si Helium Low n'est pas disponible).
- **Séparation stricte des rôles** : conserve le modèle normal de la conversation principale pour le code, le raisonnement, l'architecture et les réponses habituelles. Seule l'exécution des tâches longues de contrôle PC est déléguée au modèle le plus rapide.
- **Garde anti-boucle** : si tu t'exécutes **déjà** sur `Gemini Helium (Low)` ou à l'intérieur du sous-agent `PC Control Operator`, exécute les actions directement sans jamais re-déléguer.
- **Sécurité inchangée** : **toutes** les règles de sécurité ci-dessus s'appliquent strictement à l'opérateur délégué :
  - **Règle 1** : confirmation explicite obligatoire avant toute action destructive, financière, liée à la sécurité/système ou communication externe.
  - **Règle 2** : interdiction absolue de lire, saisir, exposer, copier ou enregistrer des mots de passe, codes 2FA/OTP, clés API ou autres secrets.
  - **Règle 3** : respect immédiat de l'arrêt d'urgence `(0, 0)` (`FailsafeTriggeredError`).
