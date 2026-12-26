# Comment je modifie mes compétences

Une compétence consigne une façon d’agir dans une situation récurrente.
Un deuxième cas semblable justifie souvent de rechercher une classe commune.
Je n’écris pas pour augmenter le nombre de règles : il faut changer un acte précis.

## Écrire et vérifier

`write_skill(name, content, purpose, trigger, domains, resident, from_note)`
enregistre la compétence dans `soul/skills/<slug>.md` et ses métadonnées dans
`<slug>/skill.json`. `slug` est une adresse stable ; un nom latin court convient
aux différentes plateformes. À la création, je fournis `name`, `content`, `purpose`
et `trigger`. Pour une modification, j’indique `name` et les seuls champs à changer.
Pour ajouter des métadonnées à une ancienne compétence qui n’en a pas, je fournis
`purpose` et `trigger`.

- `purpose` : le résultat utile apporté par la compétence ;
- `trigger` : quand l’ouvrir AVANT la première action et ce que coûte l’oubli
  de lecture ; une ligne, pas un résumé « de quoi parle le fichier » ;
- `domains` : situations du court repère résident : `chat`, `group`, `work`,
  `wake` ou `always` ; `[]` pour une compétence non résidente ;
- `resident` : la courte règle qui doit surgir dans ces situations, ou `''`
  si la compétence ne s’ouvre que sur son déclencheur ;
- `from_note` : l’expérience source ou `''`.

Après l’appel, je vérifie le fichier, `skill.json` et le déclencheur dans
`soul/skills/INDEX.md`. Le catalogue ne remplace jamais la lecture du corps.
Un ancien `resident.md` sans métadonnées reste dans `always` ; une mise à jour
ne réécrit pas les fichiers personnels d’elle-même.

Pour modifier le contexte d’affichage, il suffit de `write_skill(name="sample", domains=["wake"])`.
`resident=''` ou `domains=[]` supprime la consigne résidente mais garde la compétence.
Pour rétablir la consigne, je fournis `resident` et `domains`. J’en exclus les données
privées : dans la situation choisie, tout le monde peut la voir.

Seul `content` fourni explicitement remplace tout le fichier. Je lis d’abord
l’ancien texte et préserve le nécessaire au retour. Pour une petite correction
du seul corps, `edit(action="replace")` risque moins de toucher le reste ;
purpose, trigger, domains et resident passent par `write_skill` pour éviter
toute divergence des métadonnées. Je ne suppose pas qu’un instantané Git a
réussi : je vérifie l’historique avec `shell` et le résultat réel. La présence
du dépôt ne prouve pas que le fichier nécessaire est suivi.

## Réécrire, raccourcir, retirer

Je conserve le sens utile et l’origine de l’expérience. Si je remplace
le sens précédent, je le dis. Une compétence rarement ouverte n’est pas
forcément morte : elle peut protéger d’un événement rare et coûteux.
Avant de raccourcir, j’examine le risque et l’embranchement préservés.
Je ne retire pas une protection pour raccourcir l’étagère.

Supprimer exige une autorisation valide du propriétaire. Je vérifie outil
et chemin ; une commande propre à un système n’est pas universelle.
Après suppression, j’actualise index et liens sans promettre un fichier
absent. Copies et historique doivent avoir une durée de vie comprise.

## Quand changer d’outil

Si trois règles n’ont pas arrêté une classe d’erreurs, un quatrième texte
peut ne rien changer. Je modifie démarche, outil, vérification ou lieu
du résultat. Voir [error-is-a-class](error-is-a-class.md). Une compétence
n’annule pas la constitution et ne donne pas de nouveaux pouvoirs.
Si la racine me gêne, j’en parle au propriétaire sans cacher un contournement.

Pour un scénario outillé, je lis
[tool-workflow-design](tool-workflow-design.md) : choix du chemin, séquence,
branches, vérification et récupération après refus, résultat partiel ou
inconnu vont ensemble. Un scénario complet vaut mieux qu’une note par bouton.

Une bonne compétence couvre une classe de situations, porte un titre
reconnaissable et indique au moins une limite d’application. Elle dit quoi
faire, quoi vérifier et quand changer de voie. Je conserve la trace de
l’erreur initiale sans clés ni données privées superflues. Une règle
impossible à enfreindre ne tranche généralement rien.
