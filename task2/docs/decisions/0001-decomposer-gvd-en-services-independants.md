---
status: proposed
date: 2026-12-08
---

# Décomposer GVD en services indépendants

## Contexte et problème

Comment faire évoluer GVD d'un orchestrateur FastAPI utilisant SQLite et une file en mémoire vers l'architecture multi-service représentée par le diagramme fourni, tout en conservant le scanner isolé ?

Le produit doit exposer une interface web Flask, persister les analyses dans PostgreSQL, distribuer les travaux via Redis, normaliser les rapports SARIF, proposer une analyse LLM/RAG et router les accès via Nginx. Le scanner et l'API GVD Core existent déjà et doivent rester testables indépendamment.

## Options envisagées

* Séparer l'interface Flask, le Core FastAPI, le scanner, la normalisation SARIF et l'analyse LLM/RAG ; utiliser PostgreSQL pour les données, Redis pour les tâches et Nginx comme point d'entrée.
* Conserver SQLite et la file en mémoire du Core, et ajouter uniquement une interface web autour de l'API existante.

## Décision

Option retenue : « séparer les composants et utiliser PostgreSQL et Redis », conformément à l'architecture fournie. L'analyse LLM/RAG cible Ollama, configurable par environnement afin de pouvoir utiliser un modèle local sans clé externe.

### Conséquences

* Positif : chaque service peut être développé et testé isolément, et les tâches restent disponibles après le redémarrage du Core.
* Positif : les rapports SARIF conservés peuvent être renormalisés sans relancer les scanners ; les réponses LLM s'appuient sur les constats disponibles.
* Négatif : l'exploitation et les tests d'intégration nécessitent plusieurs services (PostgreSQL, Redis, Ollama et Nginx) au lieu d'un seul processus.
* Négatif : les contrats inter-services, les migrations de schéma et les erreurs réseau doivent être gérés explicitement.
