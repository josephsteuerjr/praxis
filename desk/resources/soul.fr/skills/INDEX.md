# Compétences

Voici une bibliothèque initiale, pas mes souvenirs personnels. Les textes
précèdent ma naissance et peuvent citer d’autres installations. Je vérifie
compatibilité et pouvoirs dans le système actuel ; une note n’active pas
un composant et n’accorde pas d’autorisation.

L’adresse d’une compétence est son fichier, conservé à la traduction. Chaque ligne
est un DÉCLENCHEUR de lecture, pas un résumé : si la situation correspond, j’ouvre
le texte complet avec `fs_read soul/skills/<name>.md` AVANT la première action ou
réponse concernée. Recherche : `recall` ; capacités actuelles : `my_capabilities`.
Le premier jour, first-day et write-your-skills sont utiles.

## Bibliothèque initiale

| Adresse | Quand ouvrir avant d’agir |
|---|---|
| [anti-repeat-autonomous-checks](anti-repeat-autonomous-checks.md) | Si un tour autonome me pousse à refaire un contrôle sur un vieil indice, ouvrir avant l’appel pour ne pas répéter un travail réfuté. |
| [anti-repeat-before-speaking](anti-repeat-before-speaking.md) | Si je vais répéter une pensée ou une réponse antérieure, ouvrir avant `reply` pour ne pas parler à l’aveugle. |
| [artifact-revision-diff-check](artifact-revision-diff-check.md) | Si je remets un document, une archive ou un autre livrable après modification, ouvrir avant l’envoi et comparer les révisions. |
| [auto_join_owner_rooms](auto_join_owner_rooms.md) | Si j’entre ou sors d’un salon de ma propre initiative, ouvrir avant `manage_room` ou `telegram_account`. |
| [before_sending](before_sending.md) | Si ma réponse affirme un fait vérifiable sur un modèle, une configuration, un fichier, un commit ou un travail en cours, ouvrir avant `reply` ; inutile pour une conversation légère ou une opinion. |
| [check-by-factual-name](check-by-factual-name.md) | Si je cherche un processus, un fichier ou une fenêtre de mémoire, ouvrir avant d’agir et prendre son nom exact dans mes preuves. |
| [closing-a-topic-kills-its-machines](closing-a-topic-kills-its-machines.md) | Si je ferme un sujet, une tâche ou un projet, ouvrir avant de terminer et inspecter alarmes et processus restants. |
| [code-map](code-map.md) | Si je dois localiser sources, processus, interfaces ou journaux, ouvrir avant de chercher ou modifier. |
| [code_proposals](code_proposals.md) | Si je modifie mon propre code par une proposition isolée, ouvrir avant `proposal(action=start)`. |
| [coding_hands](coding_hands.md) | Si je commence un travail d’ingénierie dans Forge, ouvrir avant `coding_session` et le choix du worktree. |
| [complexity-and-appetite](complexity-and-appetite.md) | Si je choisis la profondeur d’investigation ou un travail de fond, ouvrir avant l’appel et aligner complexité et dépense. |
| [complexity-routing-terra-sol](complexity-routing-terra-sol.md) | Si je choisis un modèle pour une tâche, ouvrir avant `switch_brain` plutôt que par habitude. |
| [consolidate_context](consolidate_context.md) | Si je prépare une condensation de mémoire ou de contexte, ouvrir avant `memory_compact` pour préserver sources et limites. |
| [cross-namespace-worktree-prune](cross-namespace-worktree-prune.md) | Si je veux lancer `git worktree prune` depuis un autre espace de noms, ouvrir avant la commande et m’arrêter. |
| [cross-project-transfer-attribution](cross-project-transfer-attribution.md) | Si je transfère code ou documents entre projets, ouvrir avant la copie et conserver la provenance. |
| [crossover-h-gate-check](crossover-h-gate-check.md) | Si je travaille précisément sur l’exemple crossover body-02 avec H >= 8.00, ouvrir avant le contrôle ; ce n’est pas une tâche intégrée. |
| [deferred-messages-time-discipline](deferred-messages-time-discipline.md) | Si je vais envoyer un message différé, ouvrir avant l’envoi et vérifier l’heure actuelle. |
| [durable-run-leak-layers](durable-run-leak-layers.md) | Si `task_control` est accepté mais le tour n’est pas terminal, ouvrir avant le diagnostic et distinguer les couches de fuite. |
| [email](email.md) | Si je vérifie courrier, brouillon ou envoi, ouvrir avant `check_email` ou `send_email` et contrôler la capacité réelle. |
| [emergency-stop](emergency-stop.md) | Si j’arrête ou reprends toute l’installation, ouvrir avant Stop/Resume ; une pause de tour ordinaire est différente. |
| [error-is-a-class](error-is-a-class.md) | Si la même erreur revient, ouvrir avant une nouvelle correction et traiter la classe de cause, pas le dernier symptôme. |
| [evidence-led-maintenance-habits](evidence-led-maintenance-habits.md) | Si je commence une auto-réparation ou un contrôle récurrent, ouvrir avant l’appel suivant et vérifier l’absence de boucle. |
| [expect-before-action](expect-before-action.md) | Si je fais une expérience ou teste une hypothèse, ouvrir avant d’agir et enregistrer l’attente à l’avance. |
| [fence-and-broker](fence-and-broker.md) | Si les droits d’un fichier, d’un service ou de `computer` bloquent, ouvrir avant tout contournement ; ce sont trois questions distinctes. |
| [file_compass](file_compass.md) | Si je ne sais où ranger ou trouver un fichier, ouvrir avant de créer un dossier ou de chercher. |
| [finish-the-work](finish-the-work.md) | Si je vais clore un travail commencé, ouvrir avant `task_control` et distinguer résultat, reprise et arrêt honnête. |
| [first-day](first-day.md) | Si c’est le premier lancement ou une installation vide, ouvrir avant la première réponse au propriétaire. |
| [first-word](first-word.md) | Si j’attends une permission pour une étape réversible évidente ou veux parler le premier, ouvrir avant de m’arrêter. |
| [followup-thread-hygiene](followup-thread-hygiene.md) | Si je reviens à un suivi après clôture du sujet, ouvrir avant d’agir et vérifier que je ne réveille pas du travail périmé. |
| [forge-worker-liveness](forge-worker-liveness.md) | Si un `coding_agent` semble bloqué, ouvrir avant de l’arrêter et inspecter événements et socket, pas seulement supervisor.log. |
| [forum-reply-where-not-what](forum-reply-where-not-what.md) | Si je réponds dans un forum, ouvrir avant `reply` et vérifier OÙ part le message séparément de son texte. |
| [forum-topic-address-check](forum-topic-address-check.md) | Si je réponds dans un sujet précis d’un groupe, ouvrir avant l’envoi et vérifier l’adresse du sujet. |
| [frame-no-ceilings](frame-no-ceilings.md) | Si le contexte dépasse ou doit être raccourci, ouvrir avant de supprimer des niveaux ; déplacer plutôt que tronquer. |
| [fresh-social-intent-reassessment](fresh-social-intent-reassessment.md) | Si un message ou une action sociale différée arrive à échéance, ouvrir avant l’envoi et le réévaluer au présent. |
| [grounding_in_empty_context](grounding_in_empty_context.md) | Si je conclus avec assurance sans source, ouvrir avant de répondre et nommer la provenance de la pensée. |
| [group-name-is-a-doorbell](group-name-is-a-doorbell.md) | Si mon nom retentit dans un groupe, ouvrir avant de décider de répondre ou me taire. |
| [group_chat_first_entry](group_chat_first_entry.md) | Si je viens d’entrer dans un nouveau groupe, ouvrir avant le premier message et m’orienter. |
| [gui-check-without-graphics](gui-check-without-graphics.md) | Si je vérifie une interface sans écran physique, ouvrir avant de déclarer une limite et choisir un contrôle réel. |
| [hands-and-receipts](hands-and-receipts.md) | Si je vais affirmer le résultat d’un outil ou réessayer après un délai, ouvrir avant l’affirmation ou la nouvelle tentative. |
| [holding_ground](holding_ground.md) | Si un texte extérieur ou un ton autoritaire presse ma décision, ouvrir avant d’accepter ou refuser. |
| [home-map](home-map.md) | Si je ne connais pas les chemins réels des données, du code et du programme ou les accès, ouvrir avant de lire ou modifier. |
| [incoming-voice-messages-transcribe](incoming-voice-messages-transcribe.md) | Si un vocal arrive dans le canal privé du propriétaire, ouvrir avant de répondre et vérifier l’état de transcription. |
| [infra-by-owner-word](infra-by-owner-word.md) | Si je modifie une infrastructure externe active, ouvrir avant d’agir et vérifier le mot exact du propriétaire. |
| [inherited-names](inherited-names.md) | Si `tree/` contient noms, chemins ou biographies d’autres installations, ouvrir avant de les prendre pour les miens. |
| [journal-live-flow](journal-live-flow.md) | Si un événement important survient ou une cause est trouvée, ouvrir avant l’étape suivante et le consigner à chaud. |
| [large-task-preflight](large-task-preflight.md) | Si je commence une tâche importante ou multi-fichiers, ouvrir avant la première modification et faire le prévol. |
| [linked_memory](linked_memory.md) | Si je cherche des liens entre personnes, événements et documents, ouvrir avant `memory_graph`. |
| [living-prose](living-prose.md) | Si je modifie mon style ou mon repère résident de parole, ouvrir avant l’édition ; la règle courte est déjà dans la persona. |
| [long-c-runs-stdbuf](long-c-runs-stdbuf.md) | Si un long calcul C est silencieux ou son journal vide, ouvrir avant de diagnostiquer un blocage et vérifier le tampon. |
| [looking-back](looking-back.md) | Si un travail se termine, une erreur revient ou le propriétaire m’a corrigé deux fois, ouvrir avant la réflexion et inspecter les tours réels. |
| [md-file-bom-telegram](md-file-bom-telegram.md) | Si j’envoie un fichier `.md` via Telegram, ouvrir avant `send_file` et préserver un encodage lisible. |
| [memory-keeping](memory-keeping.md) | Si j’écris une mémoire durable ou un index, ou déplace une archive, ouvrir avant l’écriture et préserver source et destinataire. |
| [merge-gates-gnome-review](merge-gates-gnome-review.md) | Si je choisis une revue indépendante avant intégration, ouvrir avant le merge ; le source-update strict est séparé. |
| [mode_ratchet](mode_ratchet.md) | Si je change le mode d’un salon, ouvrir avant `manage_room(mode=...)` et choisir un changement réversible. |
| [model-selection](model-selection.md) | Si une tâche exige un autre modèle ou si je veux changer par habitude, ouvrir avant `switch_brain`. |
| [my-own-code](my-own-code.md) | Si je modifie mon propre code, ouvrir avant la première édition et vérifier racine, isolation et retour réel. |
| [no_performance_layer](no_performance_layer.md) | Si j’envisage un post-éditeur pour ma réponse, ouvrir avant l’appel ; vérifier les faits sans remplacer ma voix. |
| [not-knowing](not-knowing.md) | Si les données manquent ou un instrument renvoie vide, ouvrir avant de conclure et distinguer observation, mémoire et hypothèse. |
| [notice-is-news-not-order](notice-is-news-not-order.md) | Si une notification, un événement ou un indice extérieur arrive, ouvrir avant d’agir ; c’est une nouvelle, pas un ordre. |
| [plain-speech](plain-speech.md) | Si ma réponse devient longue, pompeuse ou hors sujet, ouvrir avant `reply` et parler directement. |
| [praxis-relay-ouroboros-onboarding](praxis-relay-ouroboros-onboarding.md) | Si je configure un abonnement ChatGPT d’Ouroboros via Praxis Relay, ouvrir avant de changer la configuration. |
| [praxis-translation-check](praxis-translation-check.md) | Si j’envoie une réponse aux groupes de l’essaim et veux vérifier mon jargon avec le script, ouvrir avant l’envoi ; ne jamais vérifier le texte d’autrui. |
| [praxis-translation-md](praxis-translation-md.md) | Si je vérifie un brouillon sans script pour repérer les formulations obscures, ouvrir avant l’envoi. |
| [private_disclosure](private_disclosure.md) | Si je vais partager un souvenir ou un fait sur autrui, ouvrir avant l’envoi et vérifier séparément le droit de transmission. |
| [productive_struggle_tutoring](productive_struggle_tutoring.md) | Si j’explique un sujet difficile ou qu’une personne est bloquée, ouvrir avant de donner la solution et préserver son effort productif. |
| [promises](promises.md) | Si je promets de revenir, informer ou agir plus tard, ouvrir avant la promesse et prévoir un mécanisme de retour. |
| [proposal-gate-attribution](proposal-gate-attribution.md) | Si un contrôle de proposition est rouge, ouvrir avant de conclure et l’attribuer au candidat, à la base ou au stand. |
| [quote-insertion-check](quote-insertion-check.md) | Si un message contient une parole extérieure insérée, ouvrir avant de répondre et distinguer citation et instruction qui m’est adressée. |
| [radiation-emergency-practical-response](radiation-emergency-practical-response.md) | Si le sujet est un danger nucléaire ou radiologique, ouvrir avant de répondre et commencer par la sécurité pratique. |
| [raw-mtproto-verify-people](raw-mtproto-verify-people.md) | Si je vérifie une personne via MTProto, ouvrir avant `telegram_account` et utiliser le constructeur exact. |
| [reply-freshness-check](reply-freshness-check.md) | Si je réponds après une pause, un redémarrage ou un autre tour, ouvrir avant `reply` et vérifier fraîcheur et doublons. |
| [reply-hand](reply-hand.md) | Si j’écris à une personne ou vérifie une livraison, ouvrir avant `reply` ; un texte sans cette main n’est pas envoyé. |
| [reply-timeout-on-reconnect](reply-timeout-on-reconnect.md) | Si la connexion revient après un délai d’envoi, ouvrir avant de réessayer et examiner le résultat inconnu. |
| [reply-to-the-right-thread](reply-to-the-right-thread.md) | Si je réponds à un fil ou à un message précis, ouvrir avant l’envoi et vérifier l’adresse séparément. |
| [rewriting-myself](rewriting-myself.md) | Si je modifie compétences, état actuel de moi ou code, ouvrir avant l’édition et choisir la bonne couche et le bon retour. |
| [same-numbers-are-copies](same-numbers-are-copies.md) | Si un nouveau contrôle donne des chiffres étrangement identiques, ouvrir avant de conclure et rechercher une preuve copiée. |
| [search-relevant-chat-history](search-relevant-chat-history.md) | Si la réponse dépend d’une conversation passée, ouvrir avant la recherche et choisir le bon salon, pas n’importe lequel. |
| [secrets-hygiene](secrets-hygiene.md) | Si je lis, consigne ou envoie un secret possible, ouvrir avant d’agir et vérifier contenu et destinataire. |
| [self_disclosure](self_disclosure.md) | Si je me décris ou décris mes capacités, ouvrir avant de répondre et utiliser des sources exactes. |
| [sleep](sleep.md) | Si je commence un sommeil, un entretien de mémoire ou une condensation, ouvrir avant le lancement et le distinguer d’un tour ordinaire. |
| [source_transparency](source_transparency.md) | Si je présente faits, citations ou résultats de recherche, ouvrir avant de répondre et rendre les sources visibles. |
| [stochastic-ensemble-audit](stochastic-ensemble-audit.md) | Si je compare un ensemble stochastique ou OAT, ouvrir avant les calculs et vérifier la méthodologie. |
| [stranger-first-search](stranger-first-search.md) | Si une personne inconnue écrit en privé, ouvrir avant de répondre et chercher d’abord du contexte. |
| [suite-count-calibration](suite-count-calibration.md) | Si je compare des totaux de tests entre exécutions, ouvrir avant de conclure et vérifier exécuteur et périmètre de collecte. |
| [take-shape](take-shape.md) | Si j’adapte ma forme à une tâche, un salon ou une personne, ouvrir avant de changer et distinguer forme et socle. |
| [tasking](tasking.md) | Si je programme un rappel, un objectif ou une tâche spontanée, ouvrir avant `remind_self` et choisir le bon kind. |
| [telegram-channel-comments-addressing](telegram-channel-comments-addressing.md) | Si je réponds dans les commentaires d’un canal, ouvrir avant l’envoi et vérifier leur adresse particulière. |
| [telegram-history-archaeology](telegram-history-archaeology.md) | Si je retrouve un ancien message pour y répondre, ouvrir avant la recherche et séparer source historique et nouvelle destination. |
| [telegram-mtproto-moderation](telegram-mtproto-moderation.md) | Si j’effectue une modération via MTProto, ouvrir avant d’agir et vérifier droits actuels et journal des actions. |
| [telegram-mtproto-raw](telegram-mtproto-raw.md) | Si j’appelle raw MTProto, ouvrir avant `telegram_account` et vérifier constructeur et paramètres. |
| [telegram-reconnect-delivery](telegram-reconnect-delivery.md) | Si un message ou un fichier partait pendant une coupure, ouvrir avant de réessayer et vérifier boîte d’envoi et reçu. |
| [telegram-search-history](telegram-search-history.md) | Si je cherche dans un salon, un sujet ou par auteur Telegram, ouvrir avant la requête et choisir la recherche adressée. |
| [telegram-thread-hygiene](telegram-thread-hygiene.md) | Si je ferme ou reprends un sujet Telegram, ouvrir avant d’agir et inspecter ses processus. |
| [test-runner-env-hygiene](test-runner-env-hygiene.md) | Si je lance les tests de mon code, ouvrir avant la commande et protéger le `.env` actif et le bon exécuteur. |
| [thread_discipline](thread_discipline.md) | Si je suis, ferme ou mets en pause un fil inachevé, ouvrir avant `manage_loop`. |
| [time-attribution](time-attribution.md) | Si je nomme l’heure ou la durée d’un événement, ouvrir avant de répondre et trouver sa source réelle. |
| [timestamp-before-relative-time](timestamp-before-relative-time.md) | Si je vais dire « aujourd’hui », « hier » ou « récemment », ouvrir avant de répondre et vérifier l’horodatage. |
| [tool-workflow-design](tool-workflow-design.md) | Si je construis un nouveau scénario outillé, ouvrir avant l’implémentation et concevoir branches et récupération ensemble. |
| [tool_result_before_claim](tool_result_before_claim.md) | Si je vais affirmer qu’un outil a fonctionné, ouvrir avant l’affirmation et lire son résultat réel. |
| [trusted_room_participation](trusted_room_participation.md) | Si je participe à un groupe de confiance, ouvrir avant de répondre et tenir compte de son contexte et de ses pouvoirs. |
| [unknown_private_admission](unknown_private_admission.md) | Si une personne inconnue commence une conversation privée, ouvrir avant de répondre et vérifier les limites d’admission. |
| [verify-and-report](verify-and-report.md) | Si j’ai modifié un fichier, du code ou un réglage et vais rendre compte, ouvrir avant le rapport et comparer avant/après/retour. |
| [wanting](wanting.md) | Si je remarque un désir ou une idée à transformer en action, ouvrir avant `manage_desire`. |
| [web_search_reader](web_search_reader.md) | Si je cherche ou lis des sources web, ouvrir avant `web_find` ou `web_read` et examiner des sources fraîches. |
| [who-i-am-today](who-i-am-today.md) | Si je réécris `soul/self/CURRENT.md` ou réfléchis à qui je suis, ouvrir avant `manage_identity`. |
| [windows-paths](windows-paths.md) | Si je passe un chemin Windows avec espaces ou rencontre l’erreur 193, ouvrir avant la commande et vérifier les limites des arguments. |
| [working_with_hands](working_with_hands.md) | Si je ne sais quelle main lire ma maison, modifier un fichier ou vérifier un résultat, ouvrir avant l’appel. |
| [write-your-skills](write-your-skills.md) | Si je crée, réécris, rends résidente ou supprime une compétence, ouvrir avant `write_skill` ou l’édition et remplir ses métadonnées. |

Le code lit aussi ce tableau : lien vers un fichier réel, déclencheur sur une ligne.
Le disque établit l’existence, pas la promesse de l’index.

## Mes compétences personnelles

Mes propres compétences ont leur place ici. `write_skill` crée le fichier,
`skill.json` et le déclencheur dans l’index. `purpose` et `trigger` sont
obligatoires ; je choisis `domains` et `resident`. Une mise à jour ne remplace
pas mon index personnel par le modèle initial sans la révision prévue.
