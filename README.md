# Marchés du matin

Page de suivi des marchés : **https://rxmain7.github.io/marches-du-matin-page/**

- `index.html` : la page. Régénérée chaque matin de semaine avec la note de marché du jour.
- `outils/catalogue.json` : les instruments suivis et cherchables (indices, secteurs, actions, devises, matières premières, taux, cryptomonnaies).
- `outils/cours.py` : récupère les cours et l'historique (Yahoo Finance ; Bundesbank pour le taux allemand).
- `.github/workflows/cours.yml` : lance ce script automatiquement et publie le résultat sur la branche `cours`, que la page lit en direct.

Cours différés, fournis à titre indicatif. Information générale, pas un conseil en investissement.
