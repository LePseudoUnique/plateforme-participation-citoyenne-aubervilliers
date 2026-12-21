import csv
import io
import json
import math
import os
import secrets
import smtplib
import sqlite3
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from itsdangerous import BadSignature, URLSafeTimedSerializer

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    Response,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash


SCHEMA = """
CREATE TABLE IF NOT EXISTS neighborhoods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'citizen' CHECK(role IN ('citizen', 'agent', 'admin')),
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Vie de quartier',
    author_id INTEGER NOT NULL REFERENCES users(id),
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'published', 'rejected', 'archived')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES users(id),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposal_supports (
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (proposal_id, user_id)
);

CREATE TABLE IF NOT EXISTS consultations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS consultation_options (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consultation_id INTEGER NOT NULL REFERENCES consultations(id) ON DELETE CASCADE,
    label TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS consultation_votes (
    consultation_id INTEGER NOT NULL REFERENCES consultations(id) ON DELETE CASCADE,
    option_id INTEGER NOT NULL REFERENCES consultation_options(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (consultation_id, user_id)
);

CREATE TABLE IF NOT EXISTS consultation_paper_votes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consultation_id INTEGER NOT NULL REFERENCES consultations(id) ON DELETE CASCADE,
    option_id INTEGER NOT NULL REFERENCES consultation_options(id) ON DELETE CASCADE,
    count INTEGER NOT NULL CHECK(count > 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'planned' CHECK(status IN ('planned', 'in_progress', 'completed')),
    address TEXT NOT NULL,
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    season TEXT,
    stage TEXT NOT NULL DEFAULT 'planned',
    latitude REAL,
    longitude REAL,
    estimated_budget REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Vie de quartier',
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    season TEXT,
    stage TEXT NOT NULL DEFAULT 'open',
    estimated_cost REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'selected', 'completed')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_votes (
    budget_item_id INTEGER NOT NULL REFERENCES budget_items(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (budget_item_id, user_id)
);

CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    published_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS newsletter_subscribers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    consent_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS newsletter_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    recipient_count INTEGER NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposal_amendments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES users(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'accepted', 'rejected')),
    response TEXT,
    responded_by INTEGER REFERENCES users(id),
    responded_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('proposal', 'consultation', 'project', 'budget_item')),
    entity_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    neighborhood_id INTEGER REFERENCES neighborhoods(id),
    author_id INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS participation_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    neighborhood_id INTEGER NOT NULL REFERENCES neighborhoods(id),
    topics TEXT NOT NULL,
    consent_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(email, neighborhood_id)
);

CREATE TABLE IF NOT EXISTS participation_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL REFERENCES participation_subscriptions(id) ON DELETE CASCADE,
    event_key TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    recipient_email TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'skipped', 'failed')),
    error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE(subscription_id, event_key)
);

CREATE INDEX IF NOT EXISTS idx_decision_events_entity ON decision_events(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_participation_subscriptions_scope ON participation_subscriptions(neighborhood_id, active);
CREATE INDEX IF NOT EXISTS idx_participation_alerts_status ON participation_alerts(status);
"""


STATUS_LABELS = {
    "pending": "En attente",
    "published": "Publiée",
    "rejected": "Rejetée",
    "archived": "Archivée",
    "planned": "Planifié",
    "in_progress": "En cours",
    "completed": "Terminé",
    "open": "Ouvert au vote",
    "instruction": "Instruction",
    "selected": "Projet retenu",
    "laureate": "Lauréat",
}


PROJECT_STAGES = [
    ("planned", "Planifié"),
    ("instruction", "Instruction"),
    ("selected", "Projet retenu"),
    ("laureate", "Lauréat"),
    ("in_progress", "En cours"),
    ("completed", "Terminé"),
]

BUDGET_STAGES = [
    ("open", "Ouvert au vote"),
    ("instruction", "Instruction"),
    ("selected", "Projet retenu"),
    ("laureate", "Lauréat"),
    ("completed", "Terminé"),
]


PARTICIPATION_TOPICS = {
    "proposals": "Propositions",
    "consultations": "Consultations",
    "projects": "Projets locaux",
    "budget": "Budget participatif",
}

AMENDMENT_STATUS_LABELS = {
    "pending": "En attente",
    "accepted": "Accepté",
    "rejected": "Refusé",
}

ALERT_STATUS_LABELS = {
    "pending": "En attente",
    "sent": "Envoyé",
    "skipped": "Non configuré",
    "failed": "Échec",
}

DECISION_ENTITY_TYPES = {
    "proposal": ("Proposition", "proposal_detail", "proposal_id"),
    "consultation": ("Consultation", "consultation_detail", "consultation_id"),
    "project": ("Projet local", "project_detail", "project_id"),
    "budget_item": ("Budget participatif", "budget_item_detail", "item_id"),
}


NEIGHBORHOOD_NAMES = [
    "Landy – Plaine – Marcreux – Pressensé",
    "Robespierre – Cochennec – Péri – Montfort",
    "Maladrerie / Émile Dubois",
    "Paul Bert",
    "Firmin Gémier / Sadi Carnot / République",
    "Villette / 4 Chemins",
    "Centre Ville – Victor Hugo",
    "Vallès – La Frette",
]


NEIGHBORHOOD_MAP_LAYOUT = [
    {
        "path": 'm 725.28095,2027.0314 61.89458,-1.4296 217.77277,-5.3587 148.639,-3.7991 52.9088,-1.1897 -161.3538,-401.5799 -235.67332,-586.6379 13.22571,0.4638 9.34867,0.305 18.68634,0.6038 57.99756,1.8846 9.43765,0.2389 9.51063,0.3589 42.11151,1.4526 12.98577,0.3859 11.83205,0.206 49.76363,1.7436 11.3991,-2.2895 6.1155,-18.6003 -0.105,-48.97884 1.1158,-23.64411 3.755,-17.35068 4.6609,-13.75557 10.5063,-25.03277 4.318,-12.58686 2.9033,-20.99677 0.2799,-8.00901 1.6896,-9.15472 1.2576,-6.8223 4.5059,-19.72409 8.8248,-26.9033 4.138,-11.70108 16.8748,-12.76382 4.8818,-7.61511 6.7633,-2.93027 2.9882,-1.88653 23.4012,-15.77907 49.0418,-35.91905 1.8895,-1.56661 -0.7998,-1.43764 -3.5091,-6.11448 -2.8993,-9.35467 -0.4799,-1.05574 -1.5196,-3.72607 -5.2787,-7.82905 -10.2974,-15.40216 -4.9288,-6.31243 -1.3296,-2.37541 -1.5696,-5.76256 -0.9898,-2.44039 -31.1912,-75.0843 -14.1045,-13.6716 -14.5144,-6.36541 -12.5999,-5.52263 -5.2706,-2.31642 -6.4135,-3.93702 -2.0135,-2.75331 -3.983,-5.45365 -10.8363,-7.1942 -5.5626,-14.55238 -10.3094,-3.02025 15.0143,-4.61085 -4.245,-2.12247 -16.5099,2.32442 -7.1082,-0.057 -9.0498,-5.57561 -10.6863,-14.30943 -4.8418,-9.89254 -4.5119,-4.49588 -45.39465,-34.30646 -14.8673,-12.63485 -5.80156,-8.48988 -46.08852,14.30743 -24.15398,9.74458 -35.48017,26.61637 -31.2842,45.98454 -25.89255,-15.20721 -3.86904,-2.42539 -42.79834,-26.73135 -10.30344,-7.35517 -5.10672,-5.02374 -9.30269,-7.70508 -12.98376,-10.8603 -7.16822,-6.68833 -6.67334,-5.72958 -6.0175,-6.06849 -4.10098,-4.13497 -5.97151,-6.26144 -3.43314,-3.94301 -8.4629,-10.03351 -9.92452,-11.76107 -2.24844,-2.7853 -14.71334,-17.65461 -79.93409,66.11354 43.61014,111.06834 -27.80608,17.01576 -2.55936,1.56861 -5.04974,3.32317 -8.23395,5.44664 -7.81605,3.72607 -24.4909,11.6721 22.79232,39.53815 15.93703,-1.85654 -2.63834,92.41499 3.06623,127.04135 1.48263,15.57213 -29.01077,-2.35942 -3.12422,98.98235 0.23994,8.07299 0.12997,2.74632 3.38915,71.50216 0.19295,4.111 15.60012,0.5879 -5.34867,39.7601 -1.01375,7.5251 -3.15321,23.4721 -2.16946,16.117 -6.88629,51.1853 -2.92227,27.7931 -2.38441,22.6843 -1.56461,12.4169 -0.92976,7.3582 -1.33267,10.5474 -4.98276,46.1885 -4.14397,38.4004 -0.28593,2.6493 -0.70682,6.5584 -0.76481,6.4584 -0.60185,5.0787 -0.8008,6.7583 -14.64335,124.9289 0.73081,17.4057 0.38891,4.2389 7.65609,83.2293 0.86278,22.9143 0.78281,20.7848 0.83179,13.3367 0.061,0.9698 0.27393,4.4389 0.17795,2.8992 0.68583,10.2275 4.71083,1.1897 -1.76656,33.1817 -0.29792,6.4784 -5.93453,110.7324 -9.2297,126.1286 -7.39616,101.0249 221.19391,-5.0588 9.21371,-0.3599',
        "label": ['Landy–', 'Plaine–Marcreux–', 'Pressensé'], "x": 728, "y": 1442,
    },
    {
        "path": 'm 1870.3707,798.96227 13.4567,2.89328 9.7476,0.90977 28.2229,2.49938 90.4875,3.38616 15.996,0.54686 76.401,2.63434 47.6381,1.56361 50.6174,2.10048 5.5386,0.20695 17.3057,1.45864 8.5879,-0.4049 10.7673,0.93976 9.0378,3.00026 7.728,3.1842 26.3735,9.45665 6.1284,2.20145 11.1673,4.26194 52.4669,20.06 3.0792,1.14971 11.6771,4.36192 32.8718,20.64886 27.1433,16.8318 3.0892,1.76156 24.244,15.57113 3.5391,2.20445 8.4679,5.38966 13.4766,8.79181 5.8086,3.94501 1.2097,1.10473 37.3607,-51.62814 38.2204,-51.4132 4.9488,-7.6311 -2.0195,-1.51362 -15.826,-11.87504 -3.9391,-4.00501 -0.8997,-3.983 -17.1158,-22.59538 -4.1889,-3.31417 -6.7584,-2.16146 -8.1779,-1.00175 -15.926,2.90127 -36.8609,-11.06324 -54.4864,-29.23272 -24.4239,-16.57287 -6.4184,-14.55638 7.868,-17.94053 -27.1232,-18.03251 -32.042,-35.13625 -3.1193,-3.41814 -1.2397,-17.81457 0.03,-15.58911 0.9298,-2.55137 -0.9897,-1.23169 -2.0995,-2.61135 -14.2765,-6.94027 -13.9065,-23.23722 -7.4282,-9.65659 -6.3184,-4.32892 -7.848,-2.14847 -11.4872,-7.83705 -5.7785,-0.3949 -2.0695,-1.17171 -4.7188,-2.81829 -7.1083,-6.99826 -5.7485,-3.86304 -14.6464,-4.93677 -18.4254,-7.2412 -51.3472,-10.72232 -18.1255,-2.23345 -5.1887,-1.89753 -4.049,0.082 -6.4884,2.37441 -32.7618,19.25621 -22.7444,10.44839 -18.6353,2.38641 -22.2745,-3.66109 -12.9067,-4.14897 -33.5517,3.53213 -2.3194,1.13171 -2.3994,9.92453 -7.8881,2.35641 -15.776,7.2632 -17.9655,1.63859 -11.3872,-2.69133 -21.2047,-7.57712 -11.6171,-7.37716 -18.8253,-14.95827 -14.7564,-18.50139 -6.7783,-4.68384 -16.3659,-6.03349 -4.8588,0.53686 -13.2267,5.67159 -18.4754,11.86704 -5.8286,5.60961 -18.5953,20.10099 -8.3479,35.97104 -1.6296,1.71857 -8.008,3.6301 -8.6679,13.33768 -20.2249,40.5199 3.6091,9.85155 -16.116,33.38968 -10.1475,11.12623 -8.6778,1.08073 -2.9993,1.83455 -16.3259,68.06704 29.2627,2.05349 9.5076,1.50563 2.8993,0.66383 5.6486,1.43065 27.5731,6.55336 8.8178,2.08948 31.9421,7.58611 11.4871,2.53537 23.2942,5.35667 23.2842,5.34767 17.8955,4.71782 14.0465,2.8233',
        "label": ['Robespierre–', 'Cochennec–Péri', 'Montfort'], "x": 2064, "y": 685,
    },
    {
        "path": 'm 1783.8123,1098.7706 2.4094,1.3907 5.2687,0.7498 1.3497,6.0815 3.869,8.9367 9.3377,8.327 35.5411,22.3544 33.2317,19.2052 3.6091,1.7196 3.5592,1.9295 67.4232,29.8925 14.9362,6.6184 4.8688,2.1495 3.959,1.9095 4.6089,1.7595 7.3582,2.7794 39.96,22.1344 27.0733,13.9966 17.8355,8.5478 15.3062,7.6581 14.2565,7.5781 4.4888,2.4494 6.7884,3.6991 4.9187,2.5294 7.8481,4.019 22.9043,11.3571 3.5391,1.5996 15.3762,6.9583 7.3181,3.8091 19.0553,9.9275 10.8973,5.6686 8.7678,5.1187 9.7876,5.6986 11.3871,11.0972 4.5789,7.6181 2.4794,6.7483 3.3391,5.9186 5.8686,4.2489 22.6543,17.8456 32.7119,26.7533 16.6258,15.4462 17.9856,22.4444 29.3726,22.0945 38.5204,28.4329 20.235,14.9363 55.6561,5.8885 28.7029,0.2199 55.8061,-13.4766 55.8461,-18.0855 56.6759,-39.0303 5.7285,-8.018 1.2097,-1.6896 1.2797,-1.7995 40.26,-56.336 16.126,-22.5744 6.2984,-8.6978 3.6891,-5.2887 5.3287,-7.4581 20.4549,-28.6329 -16.306,-11.5871 -3.769,-2.6793 -8.6579,-6.1485 -45.1687,-32.122 -67.3133,-47.8681 -5.1787,-3.6891 -21.2647,-15.1262 -3.3691,-2.3994 -31.0623,-21.6846 -26.0335,-18.2954 -49.5277,-34.8714 -12.1769,-8.0879 -16.9558,-8.057 -1.5696,-0.5789 -42.8094,-15.8001 -33.1217,-10.3794 11.907,-17.0367 25.0938,-35.4442 43.6091,-60.02405 16.236,-22.42741 -1.2097,-1.10473 -5.8086,-3.94501 -13.4766,-8.79181 -8.4679,-5.38966 -3.5391,-2.20445 -24.244,-15.57113 -3.0892,-1.76156 -27.1433,-16.8318 -32.8718,-20.64886 -11.6771,-4.36192 -3.0792,-1.14971 -52.4669,-20.06 -11.1673,-4.26194 -6.1284,-2.20145 -26.3735,-9.45665 -7.728,-3.1842 -9.0378,-3.00026 -10.7673,-0.93976 -8.5879,0.4049 -17.3057,-1.45864 -5.5386,-0.20695 -50.6174,-2.10048 -47.6381,-1.56361 -76.401,-2.63434 -15.996,-0.54686 -90.4875,-3.38616 -28.2229,-2.49938 -9.7476,-0.90977 -13.4567,-2.89328 -0.8397,3.80505 -21.6147,106.84439 -21.7046,94.66339 -7.6081,31.9191 -5.6386,17.9035 -13.5166,23.3252 -15.6361,21.3477',
        "label": ['Maladrerie–', 'Émile Dubois'], "x": 2152, "y": 1091,
    },
    {
        "path": 'm 1512.09,1052.844 10.1475,4.5029 26.3334,5.0827 16.016,3.4432 1.9695,0.7918 12.6069,5.0427 -8.178,19.7561 -29.4427,84.37 2.7394,0.9398 22.5543,5.6386 13.5067,2.9792 9.3377,1.6996 26.9532,2.6693 12.5669,1.4497 5.8186,0.7498 -0.3599,2.2594 130.8474,1.3097 3.0492,-25.3337 3.6291,-33.1517 2.2594,-19.7561 3.8691,-9.6446 1.8095,-2.9183 3.6891,-5.9535 2.4094,1.3907 5.2687,0.7498 1.3497,6.0815 3.869,8.9367 9.3377,8.327 35.5411,22.3544 33.2317,19.2052 3.6091,1.7196 3.5592,1.9295 67.4232,29.8925 14.9362,6.6184 4.8688,2.1495 3.959,1.9095 4.6089,1.7595 7.3582,2.7794 39.96,22.1344 27.0733,13.9966 17.8355,8.5478 15.3062,7.6581 14.2565,7.5781 4.4888,2.4494 6.7884,3.6991 4.9187,2.5294 7.8481,4.019 22.9043,11.3571 3.5391,1.5996 15.3762,6.9583 7.3181,3.8091 19.0553,9.9275 10.8973,5.6686 8.7678,5.1187 -4.5489,6.2484 -15.3561,21.1248 -97.0959,133.3268 -7.6581,10.4074 -1.6995,2.4894 -5.2887,6.9982 -14.4064,19.5552 -12.6969,17.2257 -5.3686,7.2881 -3.5192,4.7789 -18.2954,26.2534 -12.8968,17.1857 -4.9388,7.1083 -5.8985,7.928 -17.2157,24.184 -21.8146,30.6323 -2.0794,2.9093 -40.46,58.9853 -38.6903,50.9173 -2.9893,-3.0492 -3.5591,-4.2589 -26.8533,-33.5317 -28.5429,-13.5766 -3.4491,-1.6296 -3.1993,-1.2797 -118.4904,-47.3682 -3.4292,-1.3696 -3.4791,15.5461 -3.2092,11.5171 -0.7198,2.6794 -0.3599,1.3096 -2.3595,2.6994 -2.9692,1.9595 -5.5286,-8.4479 -14.9563,-24.4939 -4.149,-7.0083 -22.8843,-36.3909 -4.9288,-6.6484 -20.9947,-32.9718 -3.3192,-5.4486 -9.8376,-16.4959 -4.5988,-8.068 -11.1672,-17.0657 -5.2187,-8.188 -7.6681,-12.017 -3.4292,-5.3787 -11.3771,-17.8255 -9.2377,-13.4467 -6.4084,-9.3276 -1.8896,-3.0593 -13.3266,-21.5146 -12.6369,-20.115 -36.4409,-56.9958 -3.0593,-5.5986 -2.5893,-4.8988 -7.0483,-12.067 -5.1587,-9.1577 5.2687,-4.6389 1.4497,-3.2292 5.2087,-57.0757 2.1194,-25.1938 0.8398,-8.4179 1.2797,-6.1884 -0.7398,-7.5781 0.2299,-9.3277 3.7291,-24.034 9.4476,-52.367 1.1897,-3.899 11.1773,-59.3512 1.2896,-10.1945 8.6379,-10.8153 10.8773,-19.0343',
        "label": ['Paul Bert'], "x": 1809, "y": 1415,
    },
    {
        "path": 'm 1464.8817,1380.3125 -4.5788,3.4791 -3.7091,2.6893 -3.5191,1.2797 -6.3284,0.6898 -17.1458,-4.0289 -14.2864,-3.3592 -6.4984,-1.5296 -63.9141,-14.5164 -11.1572,-2.5294 -5.4086,-1.3197 -23.6042,-5.7185 -12.7068,-3.0893 -22.0745,-5.3586 -29.6926,-7.1982 -7.3082,-1.5297 -2.5694,6.2485 -10.1474,24.7038 -3.7991,9.2577 -50.8593,79.0403 -30.0155,46.6484 -3.7861,4.319 -15.1522,3.4791 -4.271,1.0597 -4.4548,13.7966 -10.0166,11.3372 -3.675,4.029 -12.4269,15.736 -12.9708,16.7859 -7.7631,17.9655 -2.0515,3.3192 -13.8485,17.6756 161.3538,401.5799 214.1067,-4.8188 27.2532,8.008 -0.8498,-1.9695 -2.6793,-3.5391 -11.2272,-14.1765 -32.8819,-44.089 -22.5843,-26.6933 1.1397,-4.6689 1.3796,-8.008 6.5384,-32.3519 0.5699,-3.5591 0.6598,-4.119 6.8283,-54.4964 1.7896,-14.2265 1.0497,-7.4281 0.16,-1.2597 85.4487,18.8353 -4.209,19.1152 -2.4294,12.217 63.9841,11.867 5.0987,-26.4834 2.9493,-12.4069 8.8378,-49.2877 5.3587,-23.2442 10.2674,-44.5989 0.7798,-3.3592 6.6284,-28.7928 0.8297,-3.6191 0.8598,-4.3189 11.5172,-58.8054 3.2791,-4.9288 4.229,-4.6388 -9.8376,-16.4959 -4.5988,-8.068 -11.1672,-17.0657 -5.2187,-8.188 -7.6681,-12.017 -3.4292,-5.3787 -11.3771,-17.8255 -9.2377,-13.4467 -6.4084,-9.3276 -1.8896,-3.0593 -13.3266,-21.5146 -12.6369,-20.115 -36.4409,-56.9958 -3.0593,-5.5986',
        "label": ['Firmin Gémier–', 'Sadi Carnot–', 'République'], "x": 1335, "y": 1666,
    },
    {
        "path": 'm 1601.1778,1595.4089 -4.229,4.6388 -3.2791,4.9288 -11.5172,58.8054 -0.8598,4.3189 -0.8297,3.6191 -6.6284,28.7928 -0.7798,3.3592 -10.2674,44.5989 -5.3587,23.2442 -8.8378,49.2877 -2.9493,12.4069 -5.0987,26.4834 -63.9841,-11.867 2.4294,-12.217 4.209,-19.1152 -85.4487,-18.8353 -0.16,1.2597 -1.0497,7.4281 -1.7896,14.2265 -6.8283,54.4964 -0.6598,4.119 -0.5699,3.5591 -6.5384,32.3519 -1.3796,8.008 -1.1397,4.6689 22.5843,26.6933 32.8819,44.089 11.2272,14.1765 2.6793,3.5391 0.8498,1.9695 58.9453,17.3357 51.7071,15.1463 96.356,28.2329 9.1178,3.0293 49.8675,-65.6637 73.5017,-101.6647 18.5154,-25.5336 37.0508,-50.3375 23.2242,-31.5421 15.4062,-20.275 -2.9893,-3.0492 -3.5591,-4.2589 -26.8533,-33.5317 -28.5429,-13.5766 -3.4491,-1.6296 -3.1993,-1.2797 -118.4904,-47.3682 -3.4292,-1.3696 -3.4791,15.5461 -3.2092,11.5171 -0.7198,2.6794 -0.3599,1.3096 -2.3595,2.6994 -2.9692,1.9595 -5.5286,-8.4479 -14.9563,-24.4939 -4.149,-7.0083 -22.8843,-36.3909 -4.9288,-6.6484 -20.9947,-32.9718 -3.3192,-5.4486',
        "label": ['Villette–', '4 Chemins'], "x": 1660, "y": 1880,
    },
    {
        "path": 'm 1045.1423,1613.6744 -235.67332,-586.6379 13.22571,0.4638 9.34867,0.305 18.68634,0.6038 57.99756,1.8846 9.43765,0.2389 9.51063,0.3589 42.11151,1.4526 12.98577,0.3859 11.83205,0.206 49.76363,1.7436 11.3991,-2.2895 6.1155,-18.6003 -0.105,-48.97884 1.1158,-23.64411 3.755,-17.35068 4.6609,-13.75557 10.5063,-25.03277 4.318,-12.58686 2.9033,-20.99677 0.2799,-8.00901 1.6896,-9.15472 1.2576,-6.8223 4.5059,-19.72409 8.8248,-26.9033 4.138,-11.70108 16.8748,-12.76382 4.8818,-7.61511 6.7633,-2.93027 2.9882,-1.88653 23.4012,-15.77907 49.0418,-35.91905 1.8895,-1.56661 3.3392,6.16546 5.8286,1.00076 35.1212,6.28743 22.1245,4.34292 31.0623,5.13672 4.8887,0.7848 21.1748,2.50738 4.7488,0.7908 35.891,7.01625 6.4584,1.14672 11.2672,1.1997 18.4954,1.96451 88.508,2.8073 25.0737,1.70958 24.214,-6.49539 7.5081,18.54239 2.5994,10.0075 -2.2595,12.52188 -16.8757,99.45823 -1.0898,5.71958 -1.1797,6.8313 -6.6683,36.49091 -3.8791,21.21371 -7.0982,42.53741 -9.3477,56.02901 -3.3891,16.4579 -10.8773,19.0343 -8.6379,10.8153 -1.2896,10.1945 -11.1773,59.3512 -1.1897,3.899 -9.4476,52.367 -3.7291,24.034 -0.2299,9.3277 0.7398,7.5781 -1.2797,6.1884 -0.8398,8.4179 -2.1194,25.1938 -5.2087,57.0757 -1.4497,3.2292 -5.2687,4.6389 5.1587,9.1577 7.0483,12.067 2.5893,4.8988 -4.5788,3.4791 -3.7091,2.6893 -3.5191,1.2797 -6.3284,0.6898 -17.1458,-4.0289 -14.2864,-3.3592 -6.4984,-1.5296 -63.9141,-14.5164 -11.1572,-2.5294 -5.4086,-1.3197 -23.6042,-5.7185 -12.7068,-3.0893 -22.0745,-5.3586 -29.6926,-7.1982 -7.3082,-1.5297 -2.5694,6.2485 -10.1474,24.7038 -3.7991,9.2577 -50.8593,79.0403 -30.0155,46.6484 -3.7861,4.319 -15.1522,3.4791 -4.271,1.0597 -4.4548,13.7966 -10.0166,11.3372 -3.675,4.029 -12.4269,15.736 -12.9708,16.7859 -7.7631,17.9655 -2.0515,3.3192 -13.8485,17.6756',
        "label": ['Centre-Ville', 'Victor Hugo'], "x": 1232, "y": 1096,
    },
    {
        "path": 'm 1512.09,1052.844 10.1475,4.5029 26.3334,5.0827 16.016,3.4432 1.9695,0.7918 12.6069,5.0427 -8.178,19.7561 -29.4427,84.37 2.7394,0.9398 22.5543,5.6386 13.5067,2.9792 9.3377,1.6996 26.9532,2.6693 12.5669,1.4497 5.8186,0.7498 -0.3599,2.2594 130.8474,1.3097 3.0492,-25.3337 3.6291,-33.1517 2.2594,-19.7561 3.8691,-9.6446 1.8095,-2.9183 3.6891,-5.9535 15.6361,-21.3477 13.5166,-23.3252 5.6386,-17.9035 7.6081,-31.9191 21.7046,-94.66339 21.6147,-106.84439 0.8397,-3.80505 -14.0465,-2.8233 -17.8955,-4.71782 -23.2842,-5.34767 -23.2942,-5.35667 -11.4871,-2.53537 -31.9421,-7.58611 -8.8178,-2.08948 -27.5731,-6.55336 -5.6486,-1.43065 -2.8993,-0.66383 -9.5076,-1.50563 -29.2627,-2.05349 16.3259,-68.06704 -6.8783,4.21395 -10.1475,-2.51837 -4.7488,0.42589 -17.1757,8.17696 -18.9953,4.35092 -16.2859,12.91978 -5.6686,0.88078 -14.2065,-2.54836 -30.9722,-0.60585 -0.31,-3.70308 -3.3791,3.55411 1.4996,13.6556 7.5081,18.54239 2.5994,10.0075 -2.2595,12.52188 -16.8757,99.45823 -1.0898,5.71958 -1.1797,6.8313 -6.6683,36.49091 -3.8791,21.21371 -7.0982,42.53741 -9.3477,56.02901 -3.3891,16.4579',
        "label": ['Vallès–', 'La Frette'], "x": 1684, "y": 941,
    },
]


def project_status_for_stage(stage):
    return stage if stage in ("in_progress", "completed") else "planned"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def get_db():
    if "db" not in g:
        database = current_app.config["DATABASE"]
        directory = os.path.dirname(database)
        if directory:
            os.makedirs(directory, exist_ok=True)
        g.db = sqlite3.connect(database)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    get_db().executescript(SCHEMA)
    get_db().commit()


def migrate_neighborhood_names():
    """Corrige le nom du huitième quartier sans perdre ses contenus."""
    db = get_db()
    legacy = db.execute(
        "SELECT id FROM neighborhoods WHERE name = ?", ("Fort d’Aubervilliers",)
    ).fetchone()
    if legacy is None:
        return
    current = db.execute(
        "SELECT id FROM neighborhoods WHERE name = ?", ("Vallès – La Frette",)
    ).fetchone()
    if current is None:
        db.execute(
            "UPDATE neighborhoods SET name = ? WHERE id = ?",
            ("Vallès – La Frette", legacy["id"]),
        )
    else:
        for table in ("users", "proposals", "consultations", "projects", "budget_items"):
            db.execute(
                f"UPDATE {table} SET neighborhood_id = ? WHERE neighborhood_id = ?",
                (current["id"], legacy["id"]),
            )
        db.execute("DELETE FROM neighborhoods WHERE id = ?", (legacy["id"],))
    db.commit()


def ensure_neighborhoods():
    db = get_db()
    for name in NEIGHBORHOOD_NAMES:
        if db.execute("SELECT 1 FROM neighborhoods WHERE name = ?", (name,)).fetchone() is None:
            db.execute("INSERT INTO neighborhoods (name) VALUES (?)", (name,))
    db.commit()


def migrate_neighborhood_columns():
    """Ajoute les colonnes introduites depuis les premières versions."""
    db = get_db()
    definitions = {
        "users": {"neighborhood_id": "neighborhood_id INTEGER REFERENCES neighborhoods(id)"},
        "proposals": {"neighborhood_id": "neighborhood_id INTEGER REFERENCES neighborhoods(id)"},
        "consultations": {"neighborhood_id": "neighborhood_id INTEGER REFERENCES neighborhoods(id)"},
        "projects": {
            "neighborhood_id": "neighborhood_id INTEGER REFERENCES neighborhoods(id)",
            "season": "season TEXT",
            "stage": "stage TEXT NOT NULL DEFAULT 'planned'",
        },
        "budget_items": {
            "neighborhood_id": "neighborhood_id INTEGER REFERENCES neighborhoods(id)",
            "season": "season TEXT",
            "stage": "stage TEXT NOT NULL DEFAULT 'open'",
        },
    }
    for table, columns_definition in definitions.items():
        columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        for column, definition in columns_definition.items():
            if column not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    db.commit()


def migrate_proposal_statuses():
    """Ajoute le statut archivé sans perdre les propositions existantes."""
    db = get_db()
    table = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'proposals'"
    ).fetchone()
    if table is None or "archived" in table["sql"]:
        return
    create_sql = table["sql"]
    for prefix in ("CREATE TABLE IF NOT EXISTS proposals", "CREATE TABLE proposals"):
        if prefix in create_sql:
            create_sql = create_sql.replace(prefix, "CREATE TABLE proposals_new", 1)
            break
    create_sql = create_sql.replace(
        "CHECK(status IN ('pending', 'published', 'rejected'))",
        "CHECK(status IN ('pending', 'published', 'rejected', 'archived'))",
    )
    if "CREATE TABLE proposals_new" not in create_sql or "archived" not in create_sql:
        raise RuntimeError("Impossible de migrer les statuts des propositions")
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        db.execute(create_sql)
        columns = "id, title, description, category, author_id, neighborhood_id, status, created_at"
        db.execute(f"INSERT INTO proposals_new ({columns}) SELECT {columns} FROM proposals")
        db.execute("DROP TABLE proposals")
        db.execute("ALTER TABLE proposals_new RENAME TO proposals")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute("PRAGMA foreign_keys = ON")


def backfill_extensions():
    db = get_db()
    db.execute("UPDATE projects SET season = 'BP 2026' WHERE season IS NULL OR season = ''")
    db.execute("UPDATE projects SET stage = 'in_progress' WHERE status = 'in_progress' AND stage = 'planned'")
    db.execute("UPDATE projects SET stage = 'completed' WHERE status = 'completed' AND stage = 'planned'")
    db.execute("UPDATE budget_items SET season = 'BP 2026' WHERE season IS NULL OR season = ''")
    db.execute("UPDATE budget_items SET stage = 'selected' WHERE status = 'selected' AND stage = 'open'")
    db.execute("UPDATE budget_items SET stage = 'completed' WHERE status = 'completed' AND stage = 'open'")
    if db.execute("SELECT 1 FROM articles LIMIT 1").fetchone() is None:
        db.execute(
            "INSERT INTO articles (title, body, published_at, created_at) VALUES (?, ?, ?, ?)",
            (
                "Bienvenue sur La ville en commun",
                "Proposez une idée, participez aux consultations et suivez les projets de vos huit quartiers.",
                now_iso(),
                now_iso(),
            ),
        )
    db.commit()


def backfill_neighborhoods():
    db = get_db()
    neighborhood_ids = [row["id"] for row in db.execute("SELECT id FROM neighborhoods ORDER BY id").fetchall()]
    if not neighborhood_ids:
        return
    for table in ("proposals", "consultations", "projects", "budget_items"):
        rows = db.execute(f"SELECT id FROM {table} WHERE neighborhood_id IS NULL ORDER BY id").fetchall()
        for index, row in enumerate(rows):
            db.execute(
                f"UPDATE {table} SET neighborhood_id = ? WHERE id = ?",
                (neighborhood_ids[index % len(neighborhood_ids)], row["id"]),
            )
    db.commit()


def ensure_neighborhood_teams():
    db = get_db()
    neighborhoods = db.execute("SELECT id, name FROM neighborhoods ORDER BY id").fetchall()
    for index, neighborhood in enumerate(neighborhoods, start=1):
        email = f"equipe.quartier{index}@aubervilliers.fr"
        short_name = f"Équipe quartier {index}"
        user = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if user is None:
            db.execute(
                """INSERT INTO users (name, email, password_hash, role, neighborhood_id, created_at)
                   VALUES (?, ?, ?, 'agent', ?, ?)""",
                (
                    short_name,
                    email,
                    generate_password_hash("Quartier123!"),
                    neighborhood["id"],
                    now_iso(),
                ),
            )
        else:
            # Le quartier est déjà porté par neighborhood_id : ne pas le dupliquer dans le nom.
            db.execute(
                "UPDATE users SET name = ? WHERE id = ? AND name <> ?",
                (short_name, user["id"], short_name),
            )
    db.commit()


def seed_db():
    """Insertion de données de démonstration uniquement sur une base vide."""
    db = get_db()
    created = now_iso()
    users = [
        ("Équipe Aubervilliers", "admin@aubervilliers.fr", "Admin123!", "admin"),
        ("Agent de la mairie", "agent@aubervilliers.fr", "Agent123!", "agent"),
        ("Citoyen démo", "citoyen@example.fr", "Demo123!", "citizen"),
    ]
    user_ids = {}
    for name, email, password, role in users:
        cursor = db.execute(
            "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, email, generate_password_hash(password), role, created),
        )
        user_ids[email] = cursor.lastrowid

    admin_id = user_ids["admin@aubervilliers.fr"]
    citizen_id = user_ids["citoyen@example.fr"]
    proposals = [
        (
            "Un jardin partagé rue des Écoles",
            "Créer un jardin partagé avec des plates-bandes, des composteurs et un espace de rencontre pour les habitants.",
            "Vie de quartier",
            citizen_id,
            "published",
        ),
        (
            "Des jeux pour les jeunes du quartier",
            "Installer un espace de jeux extérieur sécurisé près du centre-ville pour les adolescents.",
            "Jeunesse",
            admin_id,
            "published",
        ),
        (
            "Améliorer les passages piétons",
            "Repérer les traversées dangereuses et proposer des aménagements piétons prioritaires.",
            "Mobilité",
            citizen_id,
            "pending",
        ),
    ]
    proposal_ids = []
    for title, description, category, author_id, status in proposals:
        cursor = db.execute(
            "INSERT INTO proposals (title, description, category, author_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (title, description, category, author_id, status, created),
        )
        proposal_ids.append(cursor.lastrowid)
    db.execute(
        "INSERT INTO comments (proposal_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
        (proposal_ids[0], admin_id, "Bonne idée ! La mairie étudiera les emplacements possibles.", created),
    )
    db.execute(
        "INSERT INTO proposal_supports (proposal_id, user_id, created_at) VALUES (?, ?, ?)",
        (proposal_ids[0], citizen_id, created),
    )

    active_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    consultation = db.execute(
        "INSERT INTO consultations (title, description, starts_at, ends_at, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            "Quelles priorités pour le centre-ville ?",
            "Choisissez les deux axes que la ville devrait développer en priorité cette année.",
            (active_start - timedelta(days=2)).isoformat(),
            (active_start + timedelta(days=20)).isoformat(),
            created,
        ),
    )
    consultation_id = consultation.lastrowid
    option_ids = []
    for label in ("Espaces verts et jeux", "Mobilité douce", "Culture et animations"):
        cursor = db.execute(
            "INSERT INTO consultation_options (consultation_id, label) VALUES (?, ?)",
            (consultation_id, label),
        )
        option_ids.append(cursor.lastrowid)
    db.execute(
        "INSERT INTO consultation_votes (consultation_id, option_id, user_id, created_at) VALUES (?, ?, ?, ?)",
        (consultation_id, option_ids[0], citizen_id, created),
    )

    projects = [
        (
            "Rénovation de la place du Marché",
            "Requalification des abords de la place avec davantage de végétation et de mobilier urbain.",
            "in_progress",
            "Place du Marché, Aubervilliers",
            48.9207,
            2.3730,
            180000,
        ),
        (
            "Nouvelle aire de jeux au parc",
            "Création d’une aire de jeux inclusive et d’un espace de pique-nique.",
            "planned",
            "Parc des Courtils, Aubervilliers",
            48.9260,
            2.3850,
            65000,
        ),
        (
            "Piste cyclable sécurisée",
            "Aménagement d’un axe cyclable reliant les écoles et le centre-ville.",
            "completed",
            "Avenue de la République, Aubervilliers",
            48.9180,
            2.3820,
            120000,
        ),
    ]
    for title, description, status, address, latitude, longitude, budget in projects:
        db.execute(
            "INSERT INTO projects (title, description, status, address, latitude, longitude, estimated_budget, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (title, description, status, address, latitude, longitude, budget, created),
        )

    budget_items = [
        ("Ateliers de réparation à la Maison des associations", "Des ateliers pour apprendre à réparer vélos, vêtements et petits appareils.", "Solidarité", 12000),
        ("Fresque participative sur un mur municipal", "Une fresque réalisée avec des habitants et des artistes locaux.", "Culture", 18000),
        ("Petits jardins de rue", "Des jardinières et des points d’eau pour verdir les rues.", "Environnement", 9000),
    ]
    for title, description, category, cost in budget_items:
        cursor = db.execute(
            "INSERT INTO budget_items (title, description, category, estimated_cost, status, created_at) VALUES (?, ?, ?, ?, 'open', ?)",
            (title, description, category, cost, created),
        )
        if title.startswith("Ateliers"):
            db.execute(
                "INSERT INTO budget_votes (budget_item_id, user_id, created_at) VALUES (?, ?, ?)",
                (cursor.lastrowid, citizen_id, created),
            )
    db.commit()


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        return view(**kwargs)

    return wrapped_view


def staff_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        if g.user["role"] not in ("agent", "admin"):
            abort(403)
        return view(**kwargs)

    return wrapped_view


def global_staff_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        is_global_agent = g.user["role"] == "agent" and g.user["neighborhood_id"] is None
        if g.user["role"] != "admin" and not is_global_agent:
            abort(403)
        return view(**kwargs)

    return wrapped_view


def admin_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        if g.user["role"] != "admin":
            abort(403)
        return view(**kwargs)

    return wrapped_view


def is_staff():
    return g.user is not None and g.user["role"] in ("agent", "admin")


def is_neighborhood_team():
    return (
        g.user is not None
        and g.user["role"] == "agent"
        and g.user["neighborhood_id"] is not None
    )


def can_manage_neighborhood(neighborhood_id):
    if not is_staff():
        return False
    return not is_neighborhood_team() or neighborhood_id == g.user["neighborhood_id"]


def neighborhood_from_form():
    """Un agent de quartier ne peut jamais choisir un autre territoire."""
    if is_neighborhood_team():
        return g.user["neighborhood_id"]
    neighborhood_id = request.form.get("neighborhood_id", type=int)
    if neighborhood_id is None or get_db().execute(
        "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
    ).fetchone() is None:
        raise ValueError("Quartier invalide")
    return neighborhood_id


def clean(value, max_length=5000):
    return value.strip()[:max_length] if value else ""


def parse_datetime_local(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def parse_iso_datetime(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def consultation_highlight(consultation, current_time):
    """Prépare les informations dynamiques de la consultation mise en avant."""
    item = dict(consultation)
    try:
        now = parse_iso_datetime(current_time)
        starts_at = parse_iso_datetime(consultation["starts_at"])
        ends_at = parse_iso_datetime(consultation["ends_at"])
        duration = (ends_at - starts_at).total_seconds()
        if duration <= 0:
            raise ValueError("La consultation doit avoir une durée positive")
        progress = min(100, max(0, round((now - starts_at).total_seconds() / duration * 100)))
        remaining_seconds = (ends_at - now).total_seconds()
        days_remaining = max(0, math.ceil(remaining_seconds / 86400)) if remaining_seconds > 0 else 0
        if remaining_seconds <= 0:
            deadline_label = "Clôture terminée"
        elif ends_at.date() == now.date():
            deadline_label = "Clôture aujourd’hui"
        elif days_remaining == 1:
            deadline_label = "Clôture dans 1 jour"
        else:
            deadline_label = f"Clôture dans {days_remaining} jours"
    except (AttributeError, TypeError, ValueError):
        progress = 0
        days_remaining = None
        deadline_label = "Consultez les dates de clôture"
    item.update(progress=progress, days_remaining=days_remaining, deadline_label=deadline_label)
    return item


def proposal_or_404(proposal_id):
    proposal = get_db().execute(
        "SELECT p.*, u.name AS author_name FROM proposals p JOIN users u ON u.id = p.author_id WHERE p.id = ?",
        (proposal_id,),
    ).fetchone()
    if proposal is None:
        abort(404)
    if proposal["status"] != "published":
        is_author = g.user is not None and g.user["id"] == proposal["author_id"]
        if not is_author and not can_manage_neighborhood(proposal["neighborhood_id"]):
            abort(404)
    return proposal


def consultation_results_data(consultation_id):
    db = get_db()
    consultation = db.execute("SELECT * FROM consultations WHERE id = ?", (consultation_id,)).fetchone()
    if consultation is None:
        abort(404)
    options = db.execute(
        """SELECT o.*, COUNT(v.user_id) AS vote_count,
                  COALESCE((
                      SELECT SUM(pv.count) FROM consultation_paper_votes pv
                      WHERE pv.option_id = o.id
                  ), 0) AS paper_count
           FROM consultation_options o
           LEFT JOIN consultation_votes v ON v.option_id = o.id
           WHERE o.consultation_id = ?
           GROUP BY o.id ORDER BY o.id""",
        (consultation_id,),
    ).fetchall()
    return consultation, options


def newsletter_token(subscriber):
    serializer = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    return serializer.dumps({"id": subscriber["id"], "email": subscriber["email"]})


def add_decision_event(entity_type, entity_id, event_type, title, description="", neighborhood_id=None, author_id=None, created_at=None):
    if entity_type not in DECISION_ENTITY_TYPES:
        raise ValueError("Type de décision invalide")
    db = get_db()
    table = {
        "proposal": "proposals",
        "consultation": "consultations",
        "project": "projects",
        "budget_item": "budget_items",
    }[entity_type]
    entity = db.execute(f"SELECT title FROM {table} WHERE id = ?", (entity_id,)).fetchone()
    if entity is not None and entity["title"]:
        title = f"{title} : {entity['title']}"
    cursor = db.execute(
        """INSERT INTO decision_events
           (entity_type, entity_id, event_type, title, description, neighborhood_id, author_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (entity_type, entity_id, event_type, title, description, neighborhood_id, author_id, created_at or now_iso()),
    )
    return cursor.lastrowid


def decision_events_for(entity_type, entity_id):
    return get_db().execute(
        """SELECT * FROM decision_events WHERE entity_type = ? AND entity_id = ?
           ORDER BY created_at DESC, id DESC""",
        (entity_type, entity_id),
    ).fetchall()


def decision_entity_url(entity_type, entity_id, external=False):
    if entity_type not in DECISION_ENTITY_TYPES:
        return "#"
    _label, endpoint, argument = DECISION_ENTITY_TYPES[entity_type]
    return url_for(endpoint, **{argument: entity_id}, _external=external)


def backfill_decision_events():
    """Crée une entrée initiale pour les contenus déjà présents."""
    db = get_db()

    def missing(entity_type, entity_id):
        return db.execute(
            "SELECT 1 FROM decision_events WHERE entity_type = ? AND entity_id = ? LIMIT 1",
            (entity_type, entity_id),
        ).fetchone() is None

    for row in db.execute("SELECT * FROM proposals ORDER BY id").fetchall():
        if missing("proposal", row["id"]):
            add_decision_event(
                "proposal", row["id"], "created", "Proposition créée",
                f"Statut initial : {STATUS_LABELS.get(row['status'], row['status'])}",
                row["neighborhood_id"], row["author_id"], row["created_at"],
            )
    for row in db.execute("SELECT * FROM consultations ORDER BY id").fetchall():
        if missing("consultation", row["id"]):
            add_decision_event(
                "consultation", row["id"], "created", "Consultation créée",
                f"Du {row['starts_at']} au {row['ends_at']}",
                row["neighborhood_id"], None, row["created_at"],
            )
    for row in db.execute("SELECT * FROM projects ORDER BY id").fetchall():
        if missing("project", row["id"]):
            add_decision_event(
                "project", row["id"], "created", "Projet local créé",
                f"Étape initiale : {dict(PROJECT_STAGES).get(row['stage'], row['stage'])}",
                row["neighborhood_id"], None, row["created_at"],
            )
    for row in db.execute("SELECT * FROM budget_items ORDER BY id").fetchall():
        if missing("budget_item", row["id"]):
            add_decision_event(
                "budget_item", row["id"], "created", "Projet budget créé",
                f"Étape initiale : {dict(BUDGET_STAGES).get(row['stage'], row['stage'])}",
                row["neighborhood_id"], None, row["created_at"],
            )
    # Enrichit aussi les événements créés par les versions antérieures du backfill.
    generic_titles = {
        "proposal": ("proposals", "Proposition créée"),
        "consultation": ("consultations", "Consultation créée"),
        "project": ("projects", "Projet local créé"),
        "budget_item": ("budget_items", "Projet budget créé"),
    }
    for entity_type, (table, generic_title) in generic_titles.items():
        for row in db.execute(f"SELECT id, title FROM {table}").fetchall():
            if not row["title"]:
                continue
            db.execute(
                """UPDATE decision_events SET title = ?
                   WHERE entity_type = ? AND entity_id = ? AND event_type = 'created' AND title = ?""",
                (f"{generic_title} : {row['title']}", entity_type, row["id"], generic_title),
            )
    db.commit()


def participation_topics_for(subscription):
    try:
        topics = json.loads(subscription["topics"])
    except (TypeError, ValueError):
        return []
    if not isinstance(topics, list):
        return []
    return [topic for topic in topics if topic in PARTICIPATION_TOPICS]


def participation_token(subscription):
    serializer = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    return serializer.dumps({
        "id": subscription["id"],
        "email": subscription["email"],
        "neighborhood_id": subscription["neighborhood_id"],
    })


def smtp_configuration():
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip() or os.environ.get("SMTP_USER", "").strip()
    if not host or not sender:
        return None
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    return (
        host,
        sender,
        port,
        os.environ.get("SMTP_USER", "").strip(),
        os.environ.get("SMTP_PASSWORD", ""),
        os.environ.get("SMTP_USE_TLS", "1") == "1",
    )


def queue_participation_alerts(entity_type, entity_id, topic, event_key, subject, body, neighborhood_id):
    """Enregistre une alerte par abonné concerné, sans bloquer l’action publique."""
    if topic not in PARTICIPATION_TOPICS:
        return
    db = get_db()
    url = decision_entity_url(entity_type, entity_id, external=True)
    full_body = f"{body}\n\nConsulter : {url}" if url != "#" else body
    can_send = bool(smtp_configuration()) and not current_app.config.get("TESTING")
    if neighborhood_id is None:
        subscriptions = db.execute(
            "SELECT * FROM participation_subscriptions WHERE active = 1 ORDER BY id"
        ).fetchall()
    else:
        subscriptions = db.execute(
            "SELECT * FROM participation_subscriptions WHERE neighborhood_id = ? AND active = 1 ORDER BY id",
            (neighborhood_id,),
        ).fetchall()
    for subscription in subscriptions:
        if topic not in participation_topics_for(subscription):
            continue
        try:
            db.execute(
                """INSERT INTO participation_alerts
                   (subscription_id, event_key, entity_type, entity_id, subject, body,
                    recipient_email, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    subscription["id"], event_key, entity_type, entity_id, subject,
                    full_body, subscription["email"], "pending" if can_send else "skipped", now_iso(),
                ),
            )
        except sqlite3.IntegrityError:
            continue
    db.commit()
    flush_participation_alerts()


def flush_participation_alerts():
    if current_app.config.get("TESTING"):
        return
    configuration = smtp_configuration()
    if configuration is None:
        return
    db = get_db()
    pending = db.execute(
        "SELECT * FROM participation_alerts WHERE status = 'pending' ORDER BY id"
    ).fetchall()
    if not pending:
        return
    host, sender, port, username, password, use_tls = configuration
    try:
        with smtplib.SMTP(host, port, timeout=15) as server:
            if use_tls:
                server.starttls()
            if username:
                server.login(username, password)
            for alert in pending:
                subscription = db.execute(
                    "SELECT * FROM participation_subscriptions WHERE id = ?",
                    (alert["subscription_id"],),
                ).fetchone()
                if subscription is None:
                    db.execute(
                        "UPDATE participation_alerts SET status = 'failed', error = ? WHERE id = ?",
                        ("Abonnement introuvable", alert["id"]),
                    )
                    continue
                message = EmailMessage()
                message["Subject"] = alert["subject"]
                message["From"] = sender
                message["To"] = alert["recipient_email"]
                unsubscribe_url = url_for(
                    "participation_unsubscribe",
                    token=participation_token(subscription),
                    _external=True,
                )
                message.set_content(alert["body"] + "\n\nPour vous désinscrire : " + unsubscribe_url)
                server.send_message(message)
                db.execute(
                    "UPDATE participation_alerts SET status = 'sent', sent_at = ?, error = NULL WHERE id = ?",
                    (now_iso(), alert["id"]),
                )
    except (OSError, smtplib.SMTPException, ValueError) as error:
        current_app.logger.exception("Échec de l’envoi des alertes de participation")
        db.execute(
            "UPDATE participation_alerts SET status = 'failed', error = ? WHERE status = 'pending'",
            (str(error)[:500],),
        )
    db.commit()


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-this-secret"),
        DATABASE=os.path.join(app.root_path, "data", "aubervilliers.db"),
        BUDGET_TOTAL=100000,
        MAX_VOTES_BUDGET=3,
    )
    if test_config:
        app.config.update(test_config)

    database_directory = os.path.dirname(app.config["DATABASE"])
    if database_directory:
        os.makedirs(database_directory, exist_ok=True)
    app.teardown_appcontext(close_db)

    with app.app_context():
        init_db()
        migrate_proposal_statuses()
        migrate_neighborhood_names()
        ensure_neighborhoods()
        migrate_neighborhood_columns()
        if get_db().execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
            seed_db()
        backfill_neighborhoods()
        backfill_extensions()
        backfill_decision_events()
        ensure_neighborhood_teams()

    @app.before_request
    def load_logged_in_user():
        user_id = session.get("user_id")
        g.user = None
        g.neighborhood = None
        if user_id is not None:
            g.user = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if g.user is not None and g.user["role"] == "agent" and g.user["neighborhood_id"] is not None:
            g.neighborhood = get_db().execute(
                "SELECT * FROM neighborhoods WHERE id = ?", (g.user["neighborhood_id"],)
            ).fetchone()

    @app.before_request
    def protect_forms():
        if request.method == "POST" and not app.config.get("TESTING"):
            expected = session.get("_csrf_token", "")
            supplied = request.form.get("_csrf_token", "")
            if not expected or not secrets.compare_digest(expected, supplied):
                abort(400, "Le jeton de sécurité est absent ou expiré. Rechargez la page et réessayez.")

    def csrf_token():
        if "_csrf_token" not in session:
            session["_csrf_token"] = secrets.token_hex(32)
        return session["_csrf_token"]

    @app.context_processor
    def template_globals():
        neighborhood_rows = get_db().execute("SELECT * FROM neighborhoods ORDER BY id").fetchall()
        return {
            "current_user": g.get("user"),
            "current_neighborhood": g.get("neighborhood"),
            "is_staff": is_staff(),
            "is_neighborhood_team": is_neighborhood_team(),
            "neighborhoods": neighborhood_rows,
            "neighborhood_names": {row["id"]: row["name"] for row in neighborhood_rows},
            "project_stages": PROJECT_STAGES,
            "budget_stages": BUDGET_STAGES,
            "participation_topics": PARTICIPATION_TOPICS,
            "decision_entity_types": DECISION_ENTITY_TYPES,
            "can_manage_neighborhood": can_manage_neighborhood,
            "csrf_token": csrf_token,
        }

    @app.template_filter("datefr")
    def datefr(value):
        if not value:
            return ""
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.strftime("%d/%m/%Y à %H:%M")
        except ValueError:
            return value

    @app.template_filter("money")
    def money(value):
        return f"{float(value or 0):,.0f}".replace(",", " ") + " €"

    @app.template_filter("status_label")
    def status_label(value):
        return STATUS_LABELS.get(value, value)

    @app.template_filter("amendment_status_label")
    def amendment_status_label(value):
        return AMENDMENT_STATUS_LABELS.get(value, value)

    @app.template_filter("alert_status_label")
    def alert_status_label(value):
        return ALERT_STATUS_LABELS.get(value, value)

    @app.route("/")
    def index():
        db = get_db()
        neighborhood_id = request.args.get("quartier", type=int)
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone() is None:
            neighborhood_id = None

        def scope(alias):
            if neighborhood_id is None:
                return "", []
            return f" AND {alias}.neighborhood_id = ?", [neighborhood_id]

        current_time = now_iso()
        proposal_scope, proposal_params = scope("p")
        proposals = db.execute(
            """SELECT p.*, u.name AS author_name,
                      (SELECT COUNT(*) FROM proposal_supports s WHERE s.proposal_id = p.id) AS support_count
               FROM proposals p JOIN users u ON u.id = p.author_id
               WHERE p.status = 'published'""" + proposal_scope + " ORDER BY p.created_at DESC, p.id DESC LIMIT 3",
            proposal_params,
        ).fetchall()
        consultation_scope, consultation_params = scope("c")
        consultations = db.execute(
            "SELECT * FROM consultations c WHERE c.ends_at >= ?" + consultation_scope + " ORDER BY c.starts_at LIMIT 3",
            [current_time] + consultation_params,
        ).fetchall()
        neighborhood_rows = db.execute("SELECT id, name FROM neighborhoods ORDER BY id").fetchall()
        neighborhood_names = {row["id"]: row["name"] for row in neighborhood_rows}
        featured_row = db.execute(
            "SELECT * FROM consultations c WHERE c.starts_at <= ? AND c.ends_at >= ?"
            + consultation_scope + " ORDER BY c.ends_at LIMIT 1",
            [current_time, current_time] + consultation_params,
        ).fetchone()
        featured_consultation = None
        if featured_row is not None:
            featured_consultation = consultation_highlight(featured_row, current_time)
            featured_consultation["url"] = url_for("consultation_detail", consultation_id=featured_row["id"])
            featured_consultation["neighborhood_name"] = neighborhood_names.get(
                featured_row["neighborhood_id"], "Ville entière"
            )
        home_neighborhoods = []
        for index, row in enumerate(neighborhood_rows):
            layout = NEIGHBORHOOD_MAP_LAYOUT[index % len(NEIGHBORHOOD_MAP_LAYOUT)]
            home_neighborhoods.append({
                "id": row["id"],
                "name": row["name"],
                "path": layout["path"],
                "url": url_for("index", quartier=row["id"]),
            })
        project_scope, project_params = scope("p")
        projects = db.execute(
            "SELECT * FROM projects p WHERE 1=1" + project_scope + " ORDER BY p.created_at DESC, p.id DESC LIMIT 3",
            project_params,
        ).fetchall()
        neighborhood_count = len(neighborhood_rows)
        stats = {
            "proposals": db.execute(
                "SELECT COUNT(*) FROM proposals p WHERE p.status = 'published'" + proposal_scope,
                proposal_params,
            ).fetchone()[0],
            "consultations": db.execute(
                "SELECT COUNT(*) FROM consultations c WHERE c.ends_at >= ?" + consultation_scope,
                [current_time] + consultation_params,
            ).fetchone()[0],
            "projects": db.execute(
                "SELECT COUNT(*) FROM projects p WHERE 1=1" + project_scope,
                project_params,
            ).fetchone()[0],
            "members": db.execute("SELECT COUNT(*) FROM users WHERE role = 'citizen'").fetchone()[0],
            "neighborhoods": 1 if neighborhood_id is not None else neighborhood_count,
        }
        proposals_url = (
            url_for("proposals", quartier=neighborhood_id)
            if neighborhood_id is not None else url_for("proposals")
        )
        consultations_url = (
            url_for("consultations", quartier=neighborhood_id)
            if neighborhood_id is not None else url_for("consultations")
        )
        projects_url = (
            url_for("projects", quartier=neighborhood_id)
            if neighborhood_id is not None else url_for("projects")
        )
        budget_url = (
            url_for("budget", quartier=neighborhood_id)
            if neighborhood_id is not None else url_for("budget")
        )
        return render_template(
            "index.html",
            proposals=proposals,
            consultations=consultations,
            featured_consultation=featured_consultation,
            home_neighborhoods=home_neighborhoods,
            projects=projects,
            stats=stats,
            neighborhood_id=neighborhood_id,
            proposals_url=proposals_url,
            consultations_url=consultations_url,
            projects_url=projects_url,
            budget_url=budget_url,
        )

    @app.route("/quartiers")
    def neighborhood_directory():
        rows = get_db().execute(
            """SELECT n.*,
                      (SELECT COUNT(*) FROM proposals p
                       WHERE p.neighborhood_id = n.id AND p.status = 'published') AS proposal_count,
                      (SELECT COUNT(*) FROM consultations c
                       WHERE c.neighborhood_id = n.id) AS consultation_count,
                      (SELECT COUNT(*) FROM projects p
                       WHERE p.neighborhood_id = n.id) AS project_count,
                      (SELECT COUNT(*) FROM budget_items b
                       WHERE b.neighborhood_id = n.id) AS budget_count
               FROM neighborhoods n ORDER BY n.id"""
        ).fetchall()
        items = []
        for index, row in enumerate(rows):
            item = dict(row)
            layout = NEIGHBORHOOD_MAP_LAYOUT[index % len(NEIGHBORHOOD_MAP_LAYOUT)]
            item.update(
                path=layout["path"],
                label_lines=layout["label"],
                label_x=layout["x"],
                label_y=layout["y"],
                proposals_url=url_for("proposals", quartier=item["id"]),
                consultations_url=url_for("consultations", quartier=item["id"]),
                projects_url=url_for("projects", quartier=item["id"]),
                budget_url=url_for("budget", quartier=item["id"]),
            )
            items.append(item)
        return render_template("neighborhoods.html", neighborhoods=items)

    @app.route("/actualites")
    def actualites():
        articles = get_db().execute(
            "SELECT * FROM articles ORDER BY published_at DESC, id DESC"
        ).fetchall()
        return render_template("actualites.html", articles=articles)

    @app.route("/actualites/<int:article_id>")
    def article_detail(article_id):
        article = get_db().execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
        if article is None:
            abort(404)
        return render_template("actualite_detail.html", article=article)

    @app.route("/decisions")
    def decision_feed():
        db = get_db()
        neighborhood_id = request.args.get("quartier", type=int)
        entity_type = request.args.get("type", "")
        clauses = ["(d.entity_type != 'proposal' OR p.status = 'published')"]
        params = []
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone():
            clauses.append("d.neighborhood_id = ?")
            params.append(neighborhood_id)
        else:
            neighborhood_id = None
        if entity_type in DECISION_ENTITY_TYPES:
            clauses.append("d.entity_type = ?")
            params.append(entity_type)
        else:
            entity_type = ""
        rows = db.execute(
            """SELECT d.*, n.name AS neighborhood_name
               FROM decision_events d
               LEFT JOIN neighborhoods n ON n.id = d.neighborhood_id
               LEFT JOIN proposals p ON d.entity_type = 'proposal' AND d.entity_id = p.id
               WHERE """ + " AND ".join(clauses) + """
               ORDER BY d.created_at DESC, d.id DESC LIMIT 60""",
            params,
        ).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            item["url"] = decision_entity_url(row["entity_type"], row["entity_id"])
            item["entity_label"] = DECISION_ENTITY_TYPES[row["entity_type"]][0]
            events.append(item)
        return render_template(
            "decisions.html",
            events=events,
            neighborhood_id=neighborhood_id,
            entity_type=entity_type,
        )

    @app.route("/participation/abonnement", methods=("GET", "POST"))
    def participation_subscribe():
        db = get_db()
        selected_neighborhood = (
            request.form.get("neighborhood_id", type=int)
            if request.method == "POST"
            else request.args.get("quartier", type=int)
        )
        if request.method == "POST":
            email = clean(request.form.get("email"), 200).lower()
            parts = email.split("@")
            valid_email = len(parts) == 2 and all(parts) and "." in parts[1]
            topics = [
                clean(topic, 40) for topic in request.form.getlist("topics")
                if clean(topic, 40) in PARTICIPATION_TOPICS
            ]
            consented = request.form.get("consent") in ("on", "1", "true")
            neighborhood = db.execute(
                "SELECT id FROM neighborhoods WHERE id = ?", (selected_neighborhood,)
            ).fetchone()
            if not valid_email or not consented or neighborhood is None or not topics:
                flash(
                    "Saisissez un e-mail valide, un quartier, au moins un sujet et acceptez de recevoir les alertes.",
                    "error",
                )
            else:
                topics_json = json.dumps(sorted(set(topics)))
                existing = db.execute(
                    "SELECT * FROM participation_subscriptions WHERE email = ? AND neighborhood_id = ?",
                    (email, selected_neighborhood),
                ).fetchone()
                if existing is None:
                    db.execute(
                        """INSERT INTO participation_subscriptions
                           (email, neighborhood_id, topics, consent_at, active, created_at, updated_at)
                           VALUES (?, ?, ?, ?, 1, ?, ?)""",
                        (email, selected_neighborhood, topics_json, now_iso(), now_iso(), now_iso()),
                    )
                else:
                    db.execute(
                        """UPDATE participation_subscriptions
                           SET topics = ?, consent_at = ?, active = 1, updated_at = ? WHERE id = ?""",
                        (topics_json, now_iso(), now_iso(), existing["id"]),
                    )
                db.commit()
                flash("Vos alertes de participation sont enregistrées avec votre consentement.", "success")
                return redirect(url_for("participation_subscribe", quartier=selected_neighborhood))
        return render_template(
            "participation/subscribe.html", selected_neighborhood=selected_neighborhood
        )

    @app.route("/participation/desinscription/<token>")
    def participation_unsubscribe(token):
        try:
            data = URLSafeTimedSerializer(current_app.config["SECRET_KEY"]).loads(
                token, max_age=60 * 60 * 24 * 365
            )
        except BadSignature:
            abort(400)
        db = get_db()
        subscription = db.execute(
            """SELECT * FROM participation_subscriptions
               WHERE id = ? AND email = ? AND neighborhood_id = ?""",
            (data.get("id"), data.get("email"), data.get("neighborhood_id")),
        ).fetchone()
        if subscription is None:
            abort(404)
        db.execute(
            "UPDATE participation_subscriptions SET active = 0, updated_at = ? WHERE id = ?",
            (now_iso(), subscription["id"]),
        )
        db.commit()
        return render_template(
            "participation/unsubscribed.html", subscription=subscription
        )

    @app.post("/newsletter/abonnement")
    def newsletter_subscribe():
        email = clean(request.form.get("email"), 200).lower()
        parts = email.split("@")
        valid_email = len(parts) == 2 and all(parts) and "." in parts[1]
        consented = request.form.get("consent") in ("on", "1", "true")
        if not valid_email or not consented:
            flash("Saisissez un e-mail valide et acceptez de recevoir la newsletter.", "error")
            return redirect(url_for("actualites"))
        db = get_db()
        subscriber = db.execute(
            "SELECT * FROM newsletter_subscribers WHERE email = ?", (email,)
        ).fetchone()
        if subscriber is None:
            cursor = db.execute(
                """INSERT INTO newsletter_subscribers (email, consent_at, active, created_at)
                   VALUES (?, ?, 1, ?)""",
                (email, now_iso(), now_iso()),
            )
            subscriber_id = cursor.lastrowid
        else:
            subscriber_id = subscriber["id"]
            db.execute(
                "UPDATE newsletter_subscribers SET consent_at = ?, active = 1 WHERE id = ?",
                (now_iso(), subscriber_id),
            )
        db.commit()
        flash("Votre inscription à la newsletter a été enregistrée avec votre consentement.", "success")
        return redirect(url_for("actualites"))

    @app.route("/newsletter/desinscription/<token>")
    def newsletter_unsubscribe(token):
        try:
            data = URLSafeTimedSerializer(current_app.config["SECRET_KEY"]).loads(
                token, max_age=60 * 60 * 24 * 365
            )
        except BadSignature:
            abort(400)
        db = get_db()
        subscriber = db.execute(
            "SELECT * FROM newsletter_subscribers WHERE id = ? AND email = ?",
            (data.get("id"), data.get("email")),
        ).fetchone()
        if subscriber is None:
            abort(404)
        db.execute("UPDATE newsletter_subscribers SET active = 0 WHERE id = ?", (subscriber["id"],))
        db.commit()
        return render_template("newsletter_unsubscribed.html", email=subscriber["email"])

    @app.route("/register", methods=("GET", "POST"))
    def register():
        if request.method == "POST":
            name = clean(request.form.get("name"), 120)
            email = clean(request.form.get("email"), 200).lower()
            password = request.form.get("password", "")
            if len(name) < 2 or "@" not in email or len(password) < 8:
                flash("Renseignez un nom, un e-mail valide et un mot de passe d’au moins 8 caractères.", "error")
            else:
                db = get_db()
                if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                    flash("Un compte existe déjà avec cet e-mail.", "error")
                else:
                    cursor = db.execute(
                        "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, 'citizen', ?)",
                        (name, email, generate_password_hash(password), now_iso()),
                    )
                    db.commit()
                    session.clear()
                    session["user_id"] = cursor.lastrowid
                    flash("Votre compte a été créé. Bienvenue !", "success")
                    return redirect(url_for("index"))
        return render_template("auth/register.html")

    @app.route("/login", methods=("GET", "POST"))
    def login():
        if request.method == "POST":
            email = clean(request.form.get("email"), 200).lower()
            password = request.form.get("password", "")
            user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if user is None or not check_password_hash(user["password_hash"], password):
                flash("E-mail ou mot de passe incorrect.", "error")
            else:
                session.clear()
                session["user_id"] = user["id"]
                next_url = request.args.get("next", "")
                if next_url.startswith("/") and not next_url.startswith("//"):
                    return redirect(next_url)
                flash("Vous êtes connecté.", "success")
                return redirect(url_for("index"))
        return render_template("auth/login.html")

    @app.post("/logout")
    @login_required
    def logout():
        session.clear()
        flash("Vous êtes déconnecté.", "success")
        return redirect(url_for("index"))

    @app.route("/propositions")
    def proposals():
        query = clean(request.args.get("q"), 100)
        neighborhood_id = request.args.get("quartier", type=int)
        db = get_db()
        clauses = ["p.status = 'published'", "(p.title LIKE ? OR p.description LIKE ?)"]
        params = [f"%{query}%", f"%{query}%"]
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone():
            clauses.append("p.neighborhood_id = ?")
            params.append(neighborhood_id)
        items = db.execute(
            """SELECT p.*, u.name AS author_name,
                      (SELECT COUNT(*) FROM proposal_supports s WHERE s.proposal_id = p.id) AS support_count,
                      (SELECT COUNT(*) FROM comments c WHERE c.proposal_id = p.id) AS comment_count
               FROM proposals p JOIN users u ON u.id = p.author_id
               WHERE """ + " AND ".join(clauses) + " ORDER BY p.created_at DESC, p.id DESC",
            params,
        ).fetchall()
        return render_template(
            "proposals/list.html", proposals=items, query=query, neighborhood_id=neighborhood_id
        )

    @app.route("/propositions/nouvelle", methods=("GET", "POST"))
    @login_required
    def new_proposal():
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            category = clean(request.form.get("category"), 80) or "Vie de quartier"
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("proposals/form.html")
            if len(title) < 5 or len(description) < 20:
                flash("Le titre doit contenir au moins 5 caractères et la description au moins 20.", "error")
            else:
                status = "published" if is_staff() else "pending"
                db = get_db()
                cursor = db.execute(
                    "INSERT INTO proposals (title, description, category, author_id, neighborhood_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (title, description, category, g.user["id"], neighborhood_id, status, now_iso()),
                )
                proposal_id = cursor.lastrowid
                event_id = add_decision_event(
                    "proposal", proposal_id, "created", "Proposition créée",
                    f"Statut initial : {STATUS_LABELS.get(status, status)}",
                    neighborhood_id, g.user["id"],
                )
                db.commit()
                if status == "published":
                    queue_participation_alerts(
                        "proposal", proposal_id, "proposals", f"decision:{event_id}",
                        f"Nouvelle proposition : {title}", f"{title}\n{description}", neighborhood_id,
                    )
                flash(
                    "Votre proposition est en ligne." if status == "published" else "Votre proposition a été envoyée à la modération.",
                    "success",
                )
                return redirect(url_for("proposal_detail", proposal_id=proposal_id))
        return render_template("proposals/form.html")

    @app.route("/propositions/<int:proposal_id>")
    def proposal_detail(proposal_id):
        proposal = proposal_or_404(proposal_id)
        db = get_db()
        comments = db.execute(
            """SELECT c.*, u.name AS author_name FROM comments c
               JOIN users u ON u.id = c.author_id WHERE c.proposal_id = ? ORDER BY c.created_at, c.id""",
            (proposal_id,),
        ).fetchall()
        support_count = db.execute(
            "SELECT COUNT(*) FROM proposal_supports WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()[0]
        supported = False
        if g.user is not None:
            supported = db.execute(
                "SELECT 1 FROM proposal_supports WHERE proposal_id = ? AND user_id = ?",
                (proposal_id, g.user["id"]),
            ).fetchone() is not None
        amendments = db.execute(
            """SELECT a.*, u.name AS author_name, r.name AS responder_name
               FROM proposal_amendments a
               JOIN users u ON u.id = a.author_id
               LEFT JOIN users r ON r.id = a.responded_by
               WHERE a.proposal_id = ? ORDER BY a.created_at DESC, a.id DESC""",
            (proposal_id,),
        ).fetchall()
        return render_template(
            "proposals/detail.html",
            proposal=proposal,
            comments=comments,
            support_count=support_count,
            supported=supported,
            amendments=amendments,
            timeline=decision_events_for("proposal", proposal_id),
        )

    @app.post("/propositions/<int:proposal_id>/amendements")
    @login_required
    def add_proposal_amendment(proposal_id):
        proposal = proposal_or_404(proposal_id)
        if proposal["status"] != "published":
            flash("Les amendements seront ouverts après publication de la proposition.", "error")
            return redirect(url_for("proposal_detail", proposal_id=proposal_id))
        title = clean(request.form.get("title"), 160)
        description = clean(request.form.get("description"), 5000)
        if len(title) < 5 or len(description) < 20:
            flash("L’amendement doit avoir un titre d’au moins 5 caractères et une description d’au moins 20.", "error")
        else:
            db = get_db()
            db.execute(
                """INSERT INTO proposal_amendments
                   (proposal_id, author_id, title, description, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (proposal_id, g.user["id"], title, description, now_iso()),
            )
            event_id = add_decision_event(
                "proposal", proposal_id, "amendment_submitted", "Amendement proposé",
                title, proposal["neighborhood_id"], g.user["id"],
            )
            db.commit()
            queue_participation_alerts(
                "proposal", proposal_id, "proposals", f"decision:{event_id}",
                f"Amendement proposé : {title}", f"{title}\n{description}",
                proposal["neighborhood_id"],
            )
            flash("Votre amendement a été publié pour co-construction.", "success")
        return redirect(url_for("proposal_detail", proposal_id=proposal_id) + "#co-construction")

    @app.post("/propositions/<int:proposal_id>/amendements/<int:amendment_id>/reponse")
    @staff_required
    def respond_proposal_amendment(proposal_id, amendment_id):
        proposal = proposal_or_404(proposal_id)
        db = get_db()
        amendment = db.execute(
            "SELECT * FROM proposal_amendments WHERE id = ? AND proposal_id = ?",
            (amendment_id, proposal_id),
        ).fetchone()
        if amendment is None or not can_manage_neighborhood(proposal["neighborhood_id"]):
            abort(404)
        if amendment["status"] != "pending":
            flash("La réponse à cet amendement a déjà été enregistrée.", "error")
            return redirect(url_for("proposal_detail", proposal_id=proposal_id) + "#co-construction")
        status = request.form.get("status", "")
        response = clean(request.form.get("response"), 5000)
        if status not in ("accepted", "rejected") or len(response) < 2:
            flash("Choisissez une décision et ajoutez une réponse publique.", "error")
        else:
            db.execute(
                """UPDATE proposal_amendments
                   SET status = ?, response = ?, responded_by = ?, responded_at = ? WHERE id = ?""",
                (status, response, g.user["id"], now_iso(), amendment_id),
            )
            event_id = add_decision_event(
                "proposal", proposal_id, f"amendment_{status}",
                f"Amendement {AMENDMENT_STATUS_LABELS[status].lower()}",
                f"{amendment['title']} — {response}", proposal["neighborhood_id"], g.user["id"],
            )
            db.commit()
            queue_participation_alerts(
                "proposal", proposal_id, "proposals", f"decision:{event_id}",
                f"Réponse à un amendement : {amendment['title']}",
                f"{AMENDMENT_STATUS_LABELS[status]} : {response}", proposal["neighborhood_id"],
            )
            flash("La réponse publique a été enregistrée.", "success")
        return redirect(url_for("proposal_detail", proposal_id=proposal_id) + "#co-construction")

    @app.post("/propositions/<int:proposal_id>/commentaires")
    @login_required
    def add_comment(proposal_id):
        proposal = proposal_or_404(proposal_id)
        if proposal["status"] != "published":
            flash("Les commentaires seront ouverts après publication de la proposition.", "error")
            return redirect(url_for("proposal_detail", proposal_id=proposal_id))
        body = clean(request.form.get("body"), 2000)
        if len(body) < 2:
            flash("Votre commentaire est vide.", "error")
        else:
            db = get_db()
            db.execute(
                "INSERT INTO comments (proposal_id, author_id, body, created_at) VALUES (?, ?, ?, ?)",
                (proposal_id, g.user["id"], body, now_iso()),
            )
            db.commit()
            flash("Votre commentaire a été ajouté.", "success")
        return redirect(url_for("proposal_detail", proposal_id=proposal_id))

    @app.post("/propositions/<int:proposal_id>/soutien")
    @login_required
    def toggle_support(proposal_id):
        proposal = proposal_or_404(proposal_id)
        if proposal["status"] != "published":
            flash("Le soutien sera possible après publication de la proposition.", "error")
            return redirect(url_for("proposal_detail", proposal_id=proposal_id))
        db = get_db()
        existing = db.execute(
            "SELECT 1 FROM proposal_supports WHERE proposal_id = ? AND user_id = ?",
            (proposal_id, g.user["id"]),
        ).fetchone()
        if existing:
            db.execute(
                "DELETE FROM proposal_supports WHERE proposal_id = ? AND user_id = ?",
                (proposal_id, g.user["id"]),
            )
            flash("Votre soutien a été retiré.", "success")
        else:
            db.execute(
                "INSERT INTO proposal_supports (proposal_id, user_id, created_at) VALUES (?, ?, ?)",
                (proposal_id, g.user["id"], now_iso()),
            )
            flash("Vous soutenez cette proposition.", "success")
        db.commit()
        return redirect(url_for("proposal_detail", proposal_id=proposal_id))

    @app.route("/consultations")
    def consultations():
        neighborhood_id = request.args.get("quartier", type=int)
        db = get_db()
        clauses = []
        params = []
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone():
            clauses.append("c.neighborhood_id = ?")
            params.append(neighborhood_id)
        sql = """SELECT c.*, COUNT(DISTINCT o.id) AS option_count, COUNT(DISTINCT v.user_id) AS vote_count
                 FROM consultations c
                 LEFT JOIN consultation_options o ON o.consultation_id = c.id
                 LEFT JOIN consultation_votes v ON v.consultation_id = c.id"""
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " GROUP BY c.id ORDER BY c.starts_at DESC"
        items = db.execute(sql, params).fetchall()
        return render_template(
            "consultations/list.html", consultations=items, neighborhood_id=neighborhood_id
        )

    @app.route("/consultations/<int:consultation_id>")
    def consultation_detail(consultation_id):
        db = get_db()
        consultation, options = consultation_results_data(consultation_id)
        user_vote = None
        if g.user is not None:
            row = db.execute(
                "SELECT option_id FROM consultation_votes WHERE consultation_id = ? AND user_id = ?",
                (consultation_id, g.user["id"]),
            ).fetchone()
            user_vote = row["option_id"] if row else None
        total_votes = sum(option["vote_count"] + option["paper_count"] for option in options)
        is_open = consultation["starts_at"] <= now_iso() <= consultation["ends_at"]
        return render_template(
            "consultations/detail.html",
            consultation=consultation,
            options=options,
            total_votes=total_votes,
            user_vote=user_vote,
            is_open=is_open,
            timeline=decision_events_for("consultation", consultation_id),
        )

    @app.route("/consultations/<int:consultation_id>/resultats.csv")
    def consultation_results_csv(consultation_id):
        consultation, options = consultation_results_data(consultation_id)
        total_votes = sum(option["vote_count"] + option["paper_count"] for option in options)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Option", "Votes numériques", "Votes papier", "Total", "Pourcentage"])
        for option in options:
            option_total = option["vote_count"] + option["paper_count"]
            percentage = round(option_total * 100 / total_votes, 2) if total_votes else 0
            writer.writerow(
                [option["label"], option["vote_count"], option["paper_count"], option_total, percentage]
            )
        return Response(
            "\ufeff" + output.getvalue(),
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=resultats-consultation-{consultation['id']}.csv"},
        )

    @app.post("/consultations/<int:consultation_id>/voter")
    @login_required
    def vote_consultation(consultation_id):
        db = get_db()
        consultation = db.execute("SELECT * FROM consultations WHERE id = ?", (consultation_id,)).fetchone()
        if consultation is None:
            abort(404)
        if not consultation["starts_at"] <= now_iso() <= consultation["ends_at"]:
            flash("Cette consultation n’est pas ouverte aux votes.", "error")
        elif db.execute(
            "SELECT 1 FROM consultation_votes WHERE consultation_id = ? AND user_id = ?",
            (consultation_id, g.user["id"]),
        ).fetchone():
            flash("Vous avez déjà voté dans cette consultation.", "error")
        else:
            option = db.execute(
                "SELECT id FROM consultation_options WHERE id = ? AND consultation_id = ?",
                (request.form.get("option_id", type=int), consultation_id),
            ).fetchone()
            if option is None:
                flash("Choisissez une option valide.", "error")
            else:
                db.execute(
                    "INSERT INTO consultation_votes (consultation_id, option_id, user_id, created_at) VALUES (?, ?, ?, ?)",
                    (consultation_id, option["id"], g.user["id"], now_iso()),
                )
                db.commit()
                flash("Votre vote a été enregistré.", "success")
        return redirect(url_for("consultation_detail", consultation_id=consultation_id))

    @app.route("/projets")
    def projects():
        query = clean(request.args.get("q"), 100)
        status = request.args.get("statut", "")
        neighborhood_id = request.args.get("quartier", type=int)
        season = clean(request.args.get("saison"), 80)
        stage = request.args.get("etape", "")
        clauses = ["(p.title LIKE ? OR p.description LIKE ? OR p.address LIKE ?)"]
        params = [f"%{query}%", f"%{query}%", f"%{query}%"]
        db = get_db()
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone():
            clauses.append("p.neighborhood_id = ?")
            params.append(neighborhood_id)
        if status in ("planned", "in_progress", "completed"):
            clauses.append("p.status = ?")
            params.append(status)
        if season:
            clauses.append("p.season = ?")
            params.append(season)
        if stage in dict(PROJECT_STAGES):
            clauses.append("p.stage = ?")
            params.append(stage)
        items = db.execute(
            """SELECT p.*, n.name AS neighborhood_name FROM projects p
               LEFT JOIN neighborhoods n ON n.id = p.neighborhood_id
               WHERE """ + " AND ".join(clauses) + " ORDER BY p.created_at DESC, p.id DESC",
            params,
        ).fetchall()
        seasons = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT season FROM projects WHERE season IS NOT NULL AND season != '' ORDER BY season"
            ).fetchall()
        ]
        map_projects = [
            {
                "id": project["id"],
                "title": project["title"],
                "latitude": project["latitude"],
                "longitude": project["longitude"],
                "stage": project["stage"],
                "season": project["season"],
                "neighborhood": project["neighborhood_name"] or "Ville entière",
                "url": url_for("project_detail", project_id=project["id"]),
            }
            for project in items
            if project["latitude"] is not None and project["longitude"] is not None
        ]
        return render_template(
            "projects/list.html",
            projects=items,
            query=query,
            status=status,
            neighborhood_id=neighborhood_id,
            season=season,
            stage=stage,
            seasons=seasons,
            map_projects=map_projects,
        )

    @app.route("/projets/<int:project_id>")
    def project_detail(project_id):
        project = get_db().execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None:
            abort(404)
        return render_template(
            "projects/detail.html",
            project=project,
            timeline=decision_events_for("project", project_id),
        )

    @app.route("/budget")
    def budget():
        db = get_db()
        neighborhood_id = request.args.get("quartier", type=int)
        clauses = []
        params = []
        if neighborhood_id is not None and db.execute(
            "SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)
        ).fetchone():
            clauses.append("b.neighborhood_id = ?")
            params.append(neighborhood_id)
        sql = """SELECT b.*, COUNT(v.user_id) AS vote_count FROM budget_items b
                 LEFT JOIN budget_votes v ON v.budget_item_id = b.id"""
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " GROUP BY b.id ORDER BY b.created_at, b.id"
        items = db.execute(sql, params).fetchall()
        voted_ids = set()
        vote_count = 0
        if g.user is not None:
            voted_ids = {
                row["budget_item_id"]
                for row in db.execute("SELECT budget_item_id FROM budget_votes WHERE user_id = ?", (g.user["id"],)).fetchall()
            }
            vote_count = len(voted_ids)
        return render_template(
            "budget/list.html",
            items=items,
            voted_ids=voted_ids,
            vote_count=vote_count,
            max_votes=app.config["MAX_VOTES_BUDGET"],
            budget_total=app.config["BUDGET_TOTAL"],
            neighborhood_id=neighborhood_id,
        )

    @app.route("/budget/<int:item_id>")
    def budget_item_detail(item_id):
        db = get_db()
        item = db.execute(
            """SELECT b.*, n.name AS neighborhood_name, COUNT(v.user_id) AS vote_count
               FROM budget_items b
               LEFT JOIN neighborhoods n ON n.id = b.neighborhood_id
               LEFT JOIN budget_votes v ON v.budget_item_id = b.id
               WHERE b.id = ? GROUP BY b.id""",
            (item_id,),
        ).fetchone()
        if item is None:
            abort(404)
        voted = False
        user_vote_count = 0
        if g.user is not None:
            voted = db.execute(
                "SELECT 1 FROM budget_votes WHERE budget_item_id = ? AND user_id = ?",
                (item_id, g.user["id"]),
            ).fetchone() is not None
            user_vote_count = db.execute(
                "SELECT COUNT(*) FROM budget_votes WHERE user_id = ?", (g.user["id"],)
            ).fetchone()[0]
        can_toggle = voted or (item["status"] == "open" and user_vote_count < app.config["MAX_VOTES_BUDGET"])
        return render_template(
            "budget/detail.html",
            item=item,
            voted=voted,
            can_toggle=can_toggle,
            max_votes=app.config["MAX_VOTES_BUDGET"],
            timeline=decision_events_for("budget_item", item_id),
        )

    @app.route("/budget/resultats.csv")
    def budget_results_csv():
        items = get_db().execute(
            """SELECT b.*, n.name AS neighborhood_name, COUNT(v.user_id) AS vote_count
               FROM budget_items b
               LEFT JOIN neighborhoods n ON n.id = b.neighborhood_id
               LEFT JOIN budget_votes v ON v.budget_item_id = b.id
               GROUP BY b.id ORDER BY b.season, b.id"""
        ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Saison", "Quartier", "Projet", "Étape", "Coût estimé", "Votes"])
        for item in items:
            writer.writerow(
                [
                    item["season"], item["neighborhood_name"] or "Ville entière", item["title"],
                    item["stage"], item["estimated_cost"], item["vote_count"],
                ]
            )
        return Response(
            "\ufeff" + output.getvalue(),
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=resultats-budget-participatif.csv"},
        )

    @app.post("/budget/<int:item_id>/voter")
    @login_required
    def vote_budget(item_id):
        db = get_db()
        item = db.execute("SELECT * FROM budget_items WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            abort(404)
        existing = db.execute(
            "SELECT 1 FROM budget_votes WHERE budget_item_id = ? AND user_id = ?",
            (item_id, g.user["id"]),
        ).fetchone()
        if item["status"] != "open" and not existing:
            flash("Ce projet n’est plus ouvert aux nouveaux soutiens.", "error")
            return redirect(url_for("budget"))
        if existing:
            db.execute(
                "DELETE FROM budget_votes WHERE budget_item_id = ? AND user_id = ?",
                (item_id, g.user["id"]),
            )
            flash("Votre soutien a été retiré.", "success")
        else:
            count = db.execute("SELECT COUNT(*) FROM budget_votes WHERE user_id = ?", (g.user["id"],)).fetchone()[0]
            if count >= app.config["MAX_VOTES_BUDGET"]:
                flash(f"Vous pouvez soutenir au maximum {app.config['MAX_VOTES_BUDGET']} projets.", "error")
            else:
                db.execute(
                    "INSERT INTO budget_votes (budget_item_id, user_id, created_at) VALUES (?, ?, ?)",
                    (item_id, g.user["id"], now_iso()),
                )
                flash("Votre soutien a été ajouté.", "success")
        db.commit()
        return redirect(url_for("budget"))

    @app.route("/admin/consultations/<int:consultation_id>/votes/papier", methods=("GET", "POST"))
    @staff_required
    def add_paper_votes(consultation_id):
        db = get_db()
        consultation, options = consultation_results_data(consultation_id)
        if not can_manage_neighborhood(consultation["neighborhood_id"]):
            abort(404)
        if request.method == "POST":
            option_id = request.form.get("option_id", type=int)
            count = request.form.get("count", type=int)
            option = db.execute(
                "SELECT id FROM consultation_options WHERE id = ? AND consultation_id = ?",
                (option_id, consultation_id),
            ).fetchone()
            if option is None or count is None or count <= 0:
                flash("Choisissez une option et un nombre de votes papier positif.", "error")
            else:
                db.execute(
                    """INSERT INTO consultation_paper_votes
                       (consultation_id, option_id, count, created_at) VALUES (?, ?, ?, ?)""",
                    (consultation_id, option_id, count, now_iso()),
                )
                db.commit()
                flash("Les votes papier ont été ajoutés aux résultats.", "success")
                return redirect(url_for("consultation_detail", consultation_id=consultation_id))
        return render_template(
            "admin/paper_votes.html", consultation=consultation, options=options
        )

    @app.route("/admin/actualites/nouvelle", methods=("GET", "POST"))
    @global_staff_required
    def new_article():
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            body = clean(request.form.get("body"), 10000)
            if len(title) < 5 or len(body) < 10:
                flash("Ajoutez un titre et un contenu pour l’actualité.", "error")
            else:
                db = get_db()
                db.execute(
                    "INSERT INTO articles (title, body, published_at, created_at) VALUES (?, ?, ?, ?)",
                    (title, body, now_iso(), now_iso()),
                )
                db.commit()
                flash("L’actualité a été publiée.", "success")
                return redirect(url_for("actualites"))
        return render_template("admin/article_form.html")

    @app.route("/admin/participation")
    @admin_required
    def admin_participation():
        db = get_db()
        subscriptions = db.execute(
            """SELECT s.*, n.name AS neighborhood_name
               FROM participation_subscriptions s
               LEFT JOIN neighborhoods n ON n.id = s.neighborhood_id
               ORDER BY s.created_at DESC, s.id DESC"""
        ).fetchall()
        subscription_items = []
        for row in subscriptions:
            item = dict(row)
            item["topics_labels"] = ", ".join(
                PARTICIPATION_TOPICS.get(topic, topic) for topic in participation_topics_for(row)
            )
            subscription_items.append(item)
        alerts = db.execute(
            "SELECT * FROM participation_alerts ORDER BY created_at DESC, id DESC LIMIT 40"
        ).fetchall()
        return render_template(
            "admin/participation.html",
            subscriptions=subscription_items,
            alerts=alerts,
            smtp_configured=bool(smtp_configuration()),
        )

    @app.route("/admin/participation/abonnes.csv")
    @admin_required
    def participation_subscribers_csv():
        subscriptions = get_db().execute(
            """SELECT s.*, n.name AS neighborhood_name
               FROM participation_subscriptions s
               LEFT JOIN neighborhoods n ON n.id = s.neighborhood_id
               ORDER BY s.id"""
        ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["E-mail", "Quartier", "Sujets", "Consentement", "Actif", "Inscription"])
        for subscription in subscriptions:
            topics = ", ".join(PARTICIPATION_TOPICS.get(topic, topic) for topic in participation_topics_for(subscription))
            writer.writerow(
                [
                    subscription["email"], subscription["neighborhood_name"], topics,
                    subscription["consent_at"], subscription["active"], subscription["created_at"],
                ]
            )
        return Response(
            "\ufeff" + output.getvalue(),
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=abonnements-participation.csv"},
        )

    @app.post("/admin/participation/alertes/reessayer")
    @admin_required
    def retry_participation_alerts():
        if current_app.config.get("TESTING") or smtp_configuration() is None:
            flash("L’envoi des alertes n’est pas configuré. Les alertes en échec sont conservées.", "error")
            return redirect(url_for("admin_participation"))
        db = get_db()
        db.execute(
            "UPDATE participation_alerts SET status = 'pending', error = NULL WHERE status = 'failed'"
        )
        db.commit()
        flush_participation_alerts()
        flash("Les alertes en échec ont été remises en file d’attente.", "success")
        return redirect(url_for("admin_participation"))

    @app.route("/admin/newsletter")
    @admin_required
    def admin_newsletter():
        db = get_db()
        subscribers = db.execute(
            "SELECT * FROM newsletter_subscribers ORDER BY created_at DESC, id DESC"
        ).fetchall()
        sends = db.execute(
            "SELECT * FROM newsletter_sends ORDER BY sent_at DESC, id DESC LIMIT 10"
        ).fetchall()
        smtp_configured = bool(os.environ.get("SMTP_HOST") and (os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")))
        return render_template(
            "admin/newsletter.html", subscribers=subscribers, sends=sends, smtp_configured=smtp_configured
        )

    @app.post("/admin/newsletter/envoyer")
    @admin_required
    def send_newsletter():
        subject = clean(request.form.get("subject"), 160).replace("\r", " ").replace("\n", " ")
        body = clean(request.form.get("body"), 10000)
        db = get_db()
        recipients = db.execute(
            "SELECT * FROM newsletter_subscribers WHERE active = 1 ORDER BY id"
        ).fetchall()
        if len(subject) < 3 or len(body) < 3:
            flash("Ajoutez un objet et un contenu à la newsletter.", "error")
            return redirect(url_for("admin_newsletter"))
        if not recipients:
            flash("Aucun abonné actif à contacter.", "error")
            return redirect(url_for("admin_newsletter"))
        host = os.environ.get("SMTP_HOST", "").strip()
        sender = os.environ.get("SMTP_FROM", "").strip() or os.environ.get("SMTP_USER", "").strip()
        if not host or not sender:
            flash("SMTP non configuré. Les abonnés sont enregistrés et exportables, mais aucun e-mail n’a été envoyé.", "error")
            return redirect(url_for("admin_newsletter"))
        try:
            port = int(os.environ.get("SMTP_PORT", "587"))
            with smtplib.SMTP(host, port, timeout=15) as server:
                if os.environ.get("SMTP_USE_TLS", "1") == "1":
                    server.starttls()
                username = os.environ.get("SMTP_USER", "").strip()
                if username:
                    server.login(username, os.environ.get("SMTP_PASSWORD", ""))
                for subscriber in recipients:
                    message = EmailMessage()
                    message["Subject"] = subject
                    message["From"] = sender
                    message["To"] = subscriber["email"]
                    unsubscribe_url = url_for(
                        "newsletter_unsubscribe", token=newsletter_token(subscriber), _external=True
                    )
                    message.set_content(body + "\n\nPour vous désinscrire : " + unsubscribe_url)
                    server.send_message(message)
        except (OSError, smtplib.SMTPException, ValueError):
            current_app.logger.exception("Échec de l’envoi de la newsletter")
            flash("L’envoi SMTP a échoué. Vérifiez la configuration ; les inscriptions des abonnés sont conservées.", "error")
            return redirect(url_for("admin_newsletter"))
        db.execute(
            "INSERT INTO newsletter_sends (subject, body, recipient_count, sent_at) VALUES (?, ?, ?, ?)",
            (subject, body, len(recipients), now_iso()),
        )
        db.commit()
        flash(f"Newsletter envoyée à {len(recipients)} abonné(s).", "success")
        return redirect(url_for("admin_newsletter"))

    @app.route("/admin/newsletter/abonnes.csv")
    @admin_required
    def newsletter_subscribers_csv():
        subscribers = get_db().execute(
            "SELECT * FROM newsletter_subscribers ORDER BY id"
        ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["E-mail", "Consentement", "Actif", "Inscription"])
        for subscriber in subscribers:
            writer.writerow(
                [subscriber["email"], subscriber["consent_at"], subscriber["active"], subscriber["created_at"]]
            )
        return Response(
            "\ufeff" + output.getvalue(),
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=abonnes-newsletter.csv"},
        )

    @app.post("/admin/newsletter/abonnes/<int:subscriber_id>/statut")
    @admin_required
    def toggle_subscriber(subscriber_id):
        active = 1 if request.form.get("active") == "1" else 0
        db = get_db()
        db.execute("UPDATE newsletter_subscribers SET active = ? WHERE id = ?", (active, subscriber_id))
        db.commit()
        flash("Le statut de l’abonné a été mis à jour.", "success")
        return redirect(url_for("admin_newsletter"))

    @app.route("/admin")
    @staff_required
    def admin_dashboard():
        db = get_db()
        team_id = g.user["neighborhood_id"] if is_neighborhood_team() else None

        def count(table, where=""):
            sql = f"SELECT COUNT(*) FROM {table}"
            params = ()
            if team_id is not None:
                sql += " WHERE " + (f"({where}) AND " if where else "") + "neighborhood_id = ?"
                params = (team_id,)
            elif where:
                sql += " WHERE " + where
            return db.execute(sql, params).fetchone()[0]

        counts = {
            "pending": count("proposals", "status = 'pending'"),
            "archived": count("proposals", "status = 'archived'"),
            "users": count("users"),
            "consultations": count("consultations"),
            "projects": count("projects"),
            "budget": count("budget_items"),
        }
        status_filter = request.args.get("statut", "")
        if status_filter not in ("pending", "published", "rejected", "archived"):
            status_filter = ""
        recent_sql = """SELECT p.*, u.name AS author_name FROM proposals p JOIN users u ON u.id = p.author_id"""
        clauses = []
        params = []
        if team_id is not None:
            clauses.append("p.neighborhood_id = ?")
            params.append(team_id)
        if status_filter:
            clauses.append("p.status = ?")
            params.append(status_filter)
        if clauses:
            recent_sql += " WHERE " + " AND ".join(clauses)
        recent_sql += " ORDER BY p.created_at DESC, p.id DESC LIMIT 8"
        recent = db.execute(recent_sql, params).fetchall()
        return render_template(
            "admin/dashboard.html", counts=counts, recent=recent, status_filter=status_filter
        )

    @app.route("/admin/consultations/nouvelle", methods=("GET", "POST"))
    @staff_required
    def new_consultation():
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            options = [clean(line, 200) for line in request.form.get("options", "").splitlines() if clean(line, 200)]
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("admin/consultation_form.html")
            try:
                starts_at = parse_datetime_local(request.form.get("starts_at", ""))
                ends_at = parse_datetime_local(request.form.get("ends_at", ""))
                if starts_at >= ends_at:
                    raise ValueError
            except ValueError:
                flash("Les dates de début et de fin sont invalides.", "error")
                return render_template("admin/consultation_form.html")
            if len(title) < 5 or len(description) < 10 or len(options) < 2:
                flash("Ajoutez un titre, une description et au moins deux options.", "error")
            else:
                db = get_db()
                cursor = db.execute(
                    "INSERT INTO consultations (title, description, neighborhood_id, starts_at, ends_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (title, description, neighborhood_id, starts_at, ends_at, now_iso()),
                )
                consultation_id = cursor.lastrowid
                for label in options:
                    db.execute(
                        "INSERT INTO consultation_options (consultation_id, label) VALUES (?, ?)",
                        (consultation_id, label),
                    )
                event_id = add_decision_event(
                    "consultation", consultation_id, "created", "Consultation créée",
                    f"Du {starts_at} au {ends_at}", neighborhood_id, g.user["id"],
                )
                db.commit()
                queue_participation_alerts(
                    "consultation", consultation_id, "consultations", f"decision:{event_id}",
                    f"Nouvelle consultation : {title}", f"{title}\n{description}", neighborhood_id,
                )
                flash("La consultation a été créée.", "success")
                return redirect(url_for("consultation_detail", consultation_id=consultation_id))
        return render_template("admin/consultation_form.html")

    @app.route("/admin/projets/nouveau", methods=("GET", "POST"))
    @staff_required
    def new_project():
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            address = clean(request.form.get("address"), 240)
            status = request.form.get("status", "planned")
            season = clean(request.form.get("season"), 80) or "BP 2026"
            stage = request.form.get("stage", "planned")
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("admin/project_form.html")
            try:
                estimated_budget = float(request.form.get("estimated_budget", 0) or 0)
                latitude = float(request.form["latitude"]) if request.form.get("latitude") else None
                longitude = float(request.form["longitude"]) if request.form.get("longitude") else None
                if (
                    estimated_budget < 0
                    or status not in ("planned", "in_progress", "completed")
                    or stage not in dict(PROJECT_STAGES)
                ):
                    raise ValueError
            except (ValueError, KeyError):
                flash("Vérifiez le budget, les coordonnées et le statut.", "error")
                return render_template("admin/project_form.html")
            if len(title) < 5 or len(description) < 10 or not address:
                flash("Ajoutez un titre, une description et une adresse.", "error")
            else:
                status = project_status_for_stage(stage)
                db = get_db()
                cursor = db.execute(
                    """INSERT INTO projects
                       (title, description, status, address, neighborhood_id, season, stage, latitude, longitude, estimated_budget, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (title, description, status, address, neighborhood_id, season, stage, latitude, longitude, estimated_budget, now_iso()),
                )
                project_id = cursor.lastrowid
                event_id = add_decision_event(
                    "project", project_id, "created", "Projet local créé",
                    f"Étape initiale : {dict(PROJECT_STAGES).get(stage, stage)}",
                    neighborhood_id, g.user["id"],
                )
                db.commit()
                queue_participation_alerts(
                    "project", project_id, "projects", f"decision:{event_id}",
                    f"Nouveau projet local : {title}", f"{title}\n{description}", neighborhood_id,
                )
                flash("Le projet local a été ajouté.", "success")
                return redirect(url_for("projects"))
        return render_template("admin/project_form.html")

    @app.route("/admin/projets/<int:project_id>/modifier", methods=("GET", "POST"))
    @staff_required
    def edit_project(project_id):
        db = get_db()
        project = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if project is None or not can_manage_neighborhood(project["neighborhood_id"]):
            abort(404)
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            address = clean(request.form.get("address"), 240)
            status = request.form.get("status", project["status"])
            season = clean(request.form.get("season"), 80) or project["season"] or "BP 2026"
            stage = request.form.get("stage", project["stage"])
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("admin/project_form.html", project=project)
            try:
                estimated_budget = float(request.form.get("estimated_budget", 0) or 0)
                latitude = float(request.form["latitude"]) if request.form.get("latitude") else None
                longitude = float(request.form["longitude"]) if request.form.get("longitude") else None
                if (
                    estimated_budget < 0
                    or status not in ("planned", "in_progress", "completed")
                    or stage not in dict(PROJECT_STAGES)
                ):
                    raise ValueError
            except (ValueError, KeyError):
                flash("Vérifiez le budget, les coordonnées, la saison et le statut.", "error")
                return render_template("admin/project_form.html", project=project)
            if len(title) < 5 or len(description) < 10 or not address:
                flash("Ajoutez un titre, une description et une adresse.", "error")
            else:
                status = project_status_for_stage(stage)
                db.execute(
                    """UPDATE projects SET title = ?, description = ?, status = ?, address = ?,
                       neighborhood_id = ?, season = ?, stage = ?, latitude = ?, longitude = ?,
                       estimated_budget = ? WHERE id = ?""",
                    (
                        title, description, status, address, neighborhood_id, season, stage,
                        latitude, longitude, estimated_budget, project_id,
                    ),
                )
                event_id = None
                if project["stage"] != stage:
                    event_id = add_decision_event(
                        "project", project_id, "stage_changed",
                        f"Étape : {dict(PROJECT_STAGES).get(stage, stage)}",
                        f"{title} — {dict(PROJECT_STAGES).get(stage, stage)}",
                        neighborhood_id, g.user["id"],
                    )
                db.commit()
                if event_id is not None:
                    queue_participation_alerts(
                        "project", project_id, "projects", f"decision:{event_id}",
                        f"Projet mis à jour : {title}",
                        f"Nouvelle étape : {dict(PROJECT_STAGES).get(stage, stage)}", neighborhood_id,
                    )
                flash("Le suivi du projet a été mis à jour.", "success")
                return redirect(url_for("project_detail", project_id=project_id))
        return render_template("admin/project_form.html", project=project)

    @app.route("/admin/budget/nouveau", methods=("GET", "POST"))
    @staff_required
    def new_budget_item():
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            category = clean(request.form.get("category"), 80) or "Vie de quartier"
            season = clean(request.form.get("season"), 80) or "BP 2026"
            stage = request.form.get("stage", "open")
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("admin/budget_form.html")
            try:
                estimated_cost = float(request.form.get("estimated_cost", 0) or 0)
                if estimated_cost <= 0 or stage not in dict(BUDGET_STAGES):
                    raise ValueError
            except ValueError:
                flash("Le coût estimé doit être un nombre positif.", "error")
                return render_template("admin/budget_form.html")
            if len(title) < 5 or len(description) < 10:
                flash("Ajoutez un titre et une description.", "error")
            else:
                status = "open" if stage == "open" else ("completed" if stage == "completed" else "selected")
                db = get_db()
                cursor = db.execute(
                    """INSERT INTO budget_items
                       (title, description, category, neighborhood_id, season, stage, estimated_cost, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (title, description, category, neighborhood_id, season, stage, estimated_cost, status, now_iso()),
                )
                item_id = cursor.lastrowid
                event_id = add_decision_event(
                    "budget_item", item_id, "created", "Projet budget créé",
                    f"Étape initiale : {dict(BUDGET_STAGES).get(stage, stage)}",
                    neighborhood_id, g.user["id"],
                )
                db.commit()
                queue_participation_alerts(
                    "budget_item", item_id, "budget", f"decision:{event_id}",
                    f"Nouveau projet budget : {title}", f"{title}\n{description}", neighborhood_id,
                )
                flash("Le projet de budget participatif a été ajouté.", "success")
                return redirect(url_for("budget"))
        return render_template("admin/budget_form.html")

    @app.route("/admin/budget/<int:item_id>/modifier", methods=("GET", "POST"))
    @staff_required
    def edit_budget_item(item_id):
        db = get_db()
        item = db.execute("SELECT * FROM budget_items WHERE id = ?", (item_id,)).fetchone()
        if item is None or not can_manage_neighborhood(item["neighborhood_id"]):
            abort(404)
        if request.method == "POST":
            title = clean(request.form.get("title"), 160)
            description = clean(request.form.get("description"))
            category = clean(request.form.get("category"), 80) or "Vie de quartier"
            season = clean(request.form.get("season"), 80) or item["season"] or "BP 2026"
            stage = request.form.get("stage", item["stage"])
            try:
                neighborhood_id = neighborhood_from_form()
            except ValueError:
                flash("Choisissez un quartier valide.", "error")
                return render_template("admin/budget_form.html", item=item)
            try:
                estimated_cost = float(request.form.get("estimated_cost", 0) or 0)
                if estimated_cost <= 0 or stage not in dict(BUDGET_STAGES):
                    raise ValueError
            except ValueError:
                flash("Vérifiez le coût, la saison et l’étape.", "error")
                return render_template("admin/budget_form.html", item=item)
            if len(title) < 5 or len(description) < 10:
                flash("Ajoutez un titre et une description.", "error")
            else:
                status = "open" if stage == "open" else ("completed" if stage == "completed" else "selected")
                db.execute(
                    """UPDATE budget_items SET title = ?, description = ?, category = ?,
                       neighborhood_id = ?, season = ?, stage = ?, estimated_cost = ?, status = ?
                       WHERE id = ?""",
                    (title, description, category, neighborhood_id, season, stage, estimated_cost, status, item_id),
                )
                event_id = None
                if item["stage"] != stage:
                    event_id = add_decision_event(
                        "budget_item", item_id, "stage_changed",
                        f"Étape : {dict(BUDGET_STAGES).get(stage, stage)}",
                        f"{title} — {dict(BUDGET_STAGES).get(stage, stage)}",
                        neighborhood_id, g.user["id"],
                    )
                db.commit()
                if event_id is not None:
                    queue_participation_alerts(
                        "budget_item", item_id, "budget", f"decision:{event_id}",
                        f"Projet budget mis à jour : {title}",
                        f"Nouvelle étape : {dict(BUDGET_STAGES).get(stage, stage)}", neighborhood_id,
                    )
                flash("Le suivi du projet budget a été mis à jour.", "success")
                return redirect(url_for("budget"))
        return render_template("admin/budget_form.html", item=item)

    @app.post("/admin/propositions/<int:proposal_id>/statut")
    @staff_required
    def moderate_proposal(proposal_id):
        status = request.form.get("status", "")
        if status not in ("pending", "published", "rejected", "archived"):
            abort(400)
        db = get_db()
        proposal = db.execute(
            "SELECT id, title, neighborhood_id, status FROM proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if proposal is None or not can_manage_neighborhood(proposal["neighborhood_id"]):
            abort(404)
        event_id = None
        if proposal["status"] != status:
            db.execute("UPDATE proposals SET status = ? WHERE id = ?", (status, proposal_id))
            event_id = add_decision_event(
                "proposal", proposal_id, f"status_{status}",
                f"Statut : {STATUS_LABELS.get(status, status)}",
                f"{proposal['title']} — {STATUS_LABELS.get(status, status)}",
                proposal["neighborhood_id"], g.user["id"],
            )
        db.commit()
        if event_id is not None and status == "published":
            queue_participation_alerts(
                "proposal", proposal_id, "proposals", f"decision:{event_id}",
                f"Proposition publiée : {proposal['title']}", proposal["title"],
                proposal["neighborhood_id"],
            )
        flash("Le statut de la proposition a été mis à jour.", "success")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/utilisateurs")
    @staff_required
    def admin_users():
        db = get_db()
        if is_neighborhood_team():
            users = db.execute(
                """SELECT id, name, email, role, neighborhood_id, created_at FROM users
                   WHERE neighborhood_id = ? ORDER BY created_at, id""",
                (g.user["neighborhood_id"],),
            ).fetchall()
        else:
            users = db.execute(
                "SELECT id, name, email, role, neighborhood_id, created_at FROM users ORDER BY created_at, id"
            ).fetchall()
        return render_template("admin/users.html", users=users)

    @app.post("/admin/utilisateurs/<int:user_id>/role")
    @admin_required
    def change_user_role(user_id):
        role = request.form.get("role", "")
        if role not in ("citizen", "agent", "admin"):
            abort(400)
        db = get_db()
        target = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if target is None:
            abort(404)
        if user_id == g.user["id"] and role != "admin":
            flash("Vous ne pouvez pas retirer vous-même vos droits administrateur.", "error")
        else:
            if "neighborhood_id" in request.form:
                raw_neighborhood = request.form.get("neighborhood_id", "")
                neighborhood_id = request.form.get("neighborhood_id", type=int) if raw_neighborhood else None
                if (raw_neighborhood and neighborhood_id is None) or (
                    neighborhood_id is not None
                    and db.execute("SELECT 1 FROM neighborhoods WHERE id = ?", (neighborhood_id,)).fetchone() is None
                ):
                    flash("Le quartier sélectionné est invalide.", "error")
                    return redirect(url_for("admin_users"))
            else:
                neighborhood_id = target["neighborhood_id"]
            if role == "admin":
                neighborhood_id = None
            db.execute(
                "UPDATE users SET role = ?, neighborhood_id = ? WHERE id = ?",
                (role, neighborhood_id, user_id),
            )
            db.commit()
            flash("Le rôle et l’affectation du compte ont été mis à jour.", "success")
        return redirect(url_for("admin_users"))

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template("error.html", code=403, message="Vous n’avez pas les droits pour accéder à cette page."), 403

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="La page demandée est introuvable."), 404

    return app


app = create_app()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", host="127.0.0.1", port=5000)
