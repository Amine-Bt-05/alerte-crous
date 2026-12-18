# Bot d'alerte CROUS – Île-de-France, stage chez Ipsos

Toutes les 5 minutes environ, le bot regarde les logements CROUS disponibles en Île-de-France
(CROUS de Paris, Créteil et Versailles). Pour chaque nouveau logement, il vérifie s'il est libre
pour tes dates : entrée entre le 15 février et le 1er avril 2027, sortie le 31 août 2027.
Il fait la même vérification que le bouton « Vérifier les disponibilités » du site, sans se
connecter à ton compte. Si c'est bon, tu reçois un message Telegram.

Le guide d'installation pas à pas est dans le doc « Guide d'installation du bot CROUS ».

Réglages en haut de `crous_bot.py` : dates testées, budget, zone.
