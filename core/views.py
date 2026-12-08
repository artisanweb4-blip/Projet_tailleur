import calendar as cal
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .models import (
    Abonnement, Accessoire, CatalogueModele, Client, Commande, Depense,
    Employe, LigneAccessoire, LigneCommande, SasPayTransaction, Mensuration,
    MouvementStock, Paie, Paiement, PlanAbonnement, Profil,
)
from .decorators import droit_requis
from .expiration import infos_expiration
from . import saspay
from .sauvegarde import (
    chemin_sauvegarde, creer_sauvegarde, lister_sauvegardes,
    restaurer_sauvegarde, supprimer_sauvegarde,
)
from .forms import (
    AccessoireForm, AtelierForm, AttributionLigneForm, CatalogueModeleForm,
    ClientForm, CommandeForm, DepenseForm, EmployeForm, InscriptionSaaSForm,
    PaiementForm, ProfilForm, UtilisateurCreationForm, UtilisateurEditionForm,
    VenteDirecteForm,
)

MOIS_FR = [
    "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
    "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
]

MOIS_COURT = [
    "Jan", "Fév", "Mar", "Avr", "Mai", "Jun",
    "Jul", "Aoû", "Sep", "Oct", "Nov", "Déc",
]

PALETTE_AVATAR = [
    ('#e8efff', '#2b59c3'), ('#dbeafe', '#1d4ed8'),
    ('#ecfdf5', '#059669'), ('#fff7ed', '#ea580c'),
    ('#fdf2f8', '#db2777'), ('#eef2ff', '#4f46e5'),
]

COULEURS_CHARGE = {
    'LIBRE':     ('#ecfdf5', '#059669', 'Disponible'),
    'NORMAL':    ('#eff6ff', '#0284c7', 'Charge normale'),
    'CHARGE':    ('#fffbeb', '#d97706', 'Bien chargé'),
    'SURCHARGE': ('#fef2f2', '#e11d48', 'Surchargé'),
}


# ==========================================
# HELPERS GÉNÉRAUX
# ==========================================
def get_user_atelier(user):
    profil = getattr(user, 'profil', None)
    return profil.atelier if profil else None


def _est_admin(user):
    """Administrateur (propriétaire) de l'atelier."""
    profil = getattr(user, 'profil', None)
    return bool(profil and profil.role == 'ADMIN')


def _to_decimal(valeur, defaut='0'):
    try:
        return Decimal(str(valeur if valeur not in (None, '') else defaut))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(defaut)


def _to_int(valeur, defaut=1):
    try:
        return int(valeur)
    except (TypeError, ValueError):
        return defaut


def _to_date(valeur, defaut=None):
    """Convertit 'AAAA-MM-JJ' en date, sinon renvoie le défaut."""
    if isinstance(valeur, date):
        return valeur
    if not valeur:
        return defaut
    try:
        a, m, j = (int(x) for x in str(valeur).split('-'))
        return date(a, m, j)
    except (TypeError, ValueError):
        return defaut


def _style_avatar(pk):
    bg, fg = PALETTE_AVATAR[(pk or 0) % len(PALETTE_AVATAR)]
    return f"background:{bg}; color:{fg};"


def _ventes_directes_ids(atelier):
    """IDs des commandes sans aucune ligne de couture (= ventes directes)."""
    return Commande.objects.filter(atelier=atelier).exclude(
        lignes__type_ligne='COUTURE'
    ).filter(lignes__isnull=False).distinct().values_list('id', flat=True)


# ==========================================
# HELPERS EMPLOYÉS
# ==========================================
def _employes_json(atelier):
    """Données JSON des employés actifs pour les selects dynamiques."""
    data = []
    for emp in Employe.objects.filter(
        atelier=atelier, statut='ACTIF'
    ).order_by('nom', 'prenom'):
        data.append({
            'id': emp.id,
            'nom_complet': emp.nom_complet,
            'matricule': emp.matricule,
            'poste_label': emp.get_poste_display(),
            'specialites': emp.specialites or '',
            'en_cours': emp.nb_en_cours,
            'charge': emp.niveau_charge,
            'libelle_charge': COULEURS_CHARGE[emp.niveau_charge][2],
        })
    return json.dumps(data, default=str)


# ==========================================
# HELPERS STOCK
# ==========================================
def _modele_pour_genre(genre):
    """'PAP' -> CatalogueModele | 'ACC' -> Accessoire"""
    return CatalogueModele if genre == 'PAP' else Accessoire


def _stock_actuel(obj, genre):
    return obj.stock_pret_a_porter if genre == 'PAP' else obj.stock_disponible


def _besoins_depuis_post(lignes_data):
    """Agrège les quantités demandées. Retourne {('PAP'|'ACC', id): qte}"""
    besoins = {}
    for data in lignes_data:
        qte = _to_int(data.get('quantite'), 1)
        type_ligne = data.get('type_ligne')

        if type_ligne == 'PRET_A_PORTER' and data.get('modele_id'):
            cle = ('PAP', _to_int(data['modele_id'], 0))
        elif type_ligne == 'ACCESSOIRE' and data.get('accessoire_id'):
            cle = ('ACC', _to_int(data['accessoire_id'], 0))
        else:
            continue

        if cle[1]:
            besoins[cle] = besoins.get(cle, 0) + qte
    return besoins


def _verifier_stock(atelier, besoins):
    """Vérifie la disponibilité. Retourne (ok: bool, erreurs: list[str])."""
    erreurs = []
    for (genre, obj_id), qte in besoins.items():
        obj = _modele_pour_genre(genre).objects.filter(
            pk=obj_id, atelier=atelier).first()
        if not obj:
            erreurs.append("Un article sélectionné n'existe plus dans le catalogue.")
            continue
        if not obj.stock_suffisant(qte):
            dispo = _stock_actuel(obj, genre)
            erreurs.append(
                f"Stock insuffisant pour « {obj.nom} » : "
                f"{dispo} disponible(s) pour {qte} demandé(s)."
            )
    return (len(erreurs) == 0), erreurs


def _appliquer_stock(atelier, besoins, sens, commande=None,
                     auteur=None, type_mvt='VENTE', commentaire=''):
    """
    Applique le mouvement de stock et journalise chaque opération.
    sens = -1 (sortie / vente) | sens = +1 (entrée / annulation)
    """
    for (genre, obj_id), qte in besoins.items():
        obj = _modele_pour_genre(genre).objects.select_for_update().filter(
            pk=obj_id, atelier=atelier).first()
        if not obj:
            continue

        avant = _stock_actuel(obj, genre)
        if sens < 0:
            obj.retirer_stock(qte)
        else:
            obj.remettre_stock(qte)
        apres = _stock_actuel(obj, genre)

        MouvementStock.objects.create(
            atelier=atelier,
            type_mouvement=type_mvt,
            modele=obj if genre == 'PAP' else None,
            accessoire=obj if genre == 'ACC' else None,
            commande=commande,
            quantite=sens * qte,
            stock_avant=avant,
            stock_apres=apres,
            auteur=auteur if auteur and auteur.is_authenticated else None,
            commentaire=commentaire,
        )


def _alerter_stock(request, atelier, besoins):
    """Messages d'alerte après un mouvement de sortie."""
    for (genre, obj_id) in besoins:
        obj = _modele_pour_genre(genre).objects.filter(
            pk=obj_id, atelier=atelier).first()
        if not obj:
            continue
        statut = obj.statut_stock
        reste = _stock_actuel(obj, genre)
        if statut == 'RUPTURE':
            messages.warning(
                request, f"« {obj.nom} » est maintenant en rupture de stock.")
        elif statut == 'FAIBLE':
            messages.info(
                request, f"Stock faible : « {obj.nom} » — {reste} restant(s).")


# ==========================================
# 1. AUTHENTIFICATION & SAAS ONBOARDING
# ==========================================
def inscription_saas(request):
    if request.user.is_authenticated:
        return redirect('core:dashboard')
    # Offre choisie sur la landing : ?plan=<id> (GET) ou champ caché (POST)
    plan_id = request.POST.get('plan') or request.GET.get('plan')
    plan_choisi = None
    if plan_id:
        plan_choisi = PlanAbonnement.objects.filter(
            pk=plan_id, actif=True).first()
    if request.method == 'POST':
        form = InscriptionSaaSForm(request.POST)
        if form.is_valid():
            user, atelier = form.save(plan=plan_choisi)

            # ===== OFFRE PAYANTE : le paiement est le PRÉALABLE de l'accès =====
            # L'abonnement est créé en statut SUSPENDU (abonnement non
            # fonctionnel → le middleware renverra vers /abonnement-bloque/ si
            # l'utilisateur tente de se connecter avant de payer), et on lance
            # immédiatement le checkout SasPay. Le webhook (ou le retour)
            # réactivera l'abonnement ; l'utilisateur arrivera ensuite sur la
            # page de connexion.
            if (plan_choisi is not None
                    and plan_choisi.prix_mensuel > 0
                    and saspay.est_actif()):
                abonnement = getattr(atelier, 'abonnement', None)
                if abonnement is not None:
                    abonnement.statut = 'SUSPENDU'
                    abonnement.save(update_fields=['statut'])
                lien = _initier_paiement_inscription(
                    request, user, atelier, plan_choisi)
                if lien is not None:
                    return lien
                # En cas d'erreur SasPay : le compte reste créé et suspendu ;
                # l'utilisateur passera par sa page « Abonnement » en se
                # connectant (elle affiche alors le paiement en attente).
                if abonnement is not None:
                    abonnement.statut = 'ACTIF'
                    abonnement.save(update_fields=['statut'])

            messages.success(
                request,
                f"Votre atelier « {atelier.nom} » a été créé avec succès. "
                "Connectez-vous pour accéder à votre espace.")
            # Pas de connexion automatique : on passe d'abord par la page
            # de connexion, puis la session donne accès à la boutique.
            return redirect('core:connexion')
    else:
        form = InscriptionSaaSForm()
    return render(request, 'core/inscription_saas.html', {
        'form': form, 'plan_choisi': plan_choisi,
    })


def _initier_paiement_inscription(request, user, atelier, plan):
    """Lance le checkout SasPay juste après une inscription (offre payante)
    et renvoie la redirection vers la page de paiement (ou None en cas
    d'échec — l'appelant retombe alors sur le flux « connexion » classique).

    Le total facturé = prix mensuel × MOIS PAYÉS (les mois bonus ne sont
    jamais facturés)."""
    montant = plan.total_a_payer or int(plan.prix_mensuel)
    devise = saspay.devise_pour_api(atelier.devise)
    ref = f"ABOINIT-{atelier.pk}-{uuid.uuid4().hex[:10].upper()}"
    description = (
        f"Abonnement « {plan.nom} » ({plan.duree_libelle}) — {atelier.nom}")
    tx = SasPayTransaction.objects.create(
        atelier=atelier, plan=plan, montant=montant, devise=devise,
            description=description, external_reference=ref,
    )
    base = request.build_absolute_uri('/')
    from urllib.parse import quote
    # La référence identifie PRÉCISÉMENT cette transaction au retour,
    # même si deux inscriptions se chevauchent. Le webhook SasPay est
    # configuré dans le tableau de bord (pas dans le payload).
    return_url = (base + 'saspay/retour-inscription/?ref=' + quote(ref))
    try:
        donnees = saspay.creer_checkout(
            amount=montant, currency=devise, description=description,
            external_reference=ref,
            return_url=return_url,
            customer_email=(user.email or atelier.email or ''),
            customer_name=(f"{user.first_name} {user.last_name}".strip()
                           or user.username),
        )
    except saspay.SasPayError as e:
        tx.statut = 'FAILED'
        tx.save(update_fields=['statut', 'maj_le'])
        messages.error(
            request,
            "Le compte a été créé mais le lancement du paiement en ligne a "
            f"échoué : {e} Connectez-vous puis réglez votre abonnement "
            "depuis « Mon abonnement ».")
        return None
    tx.id_saspay = donnees.get('id', '')
    tx.checkout_url = donnees.get('checkout_url', '')
    tx.save(update_fields=['id_saspay', 'checkout_url', 'maj_le'])
    if not tx.checkout_url:
        messages.error(
            request,
            "SasPay n'a pas renvoyé de lien de paiement. Connectez-vous "
            "puis réglez votre abonnement depuis « Mon abonnement ».")
        return None
    messages.info(
        request,
        "Votre espace est réservé — réglez votre abonnement pour l'activer, "
        "puis connectez-vous.")
    return redirect(tx.checkout_url)


def connexion(request):
    if request.user.is_authenticated:
        return redirect('core:dashboard')
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            messages.success(
                request,
                f"Ravi de vous revoir, {user.first_name or user.username} !")
            return redirect('core:dashboard')
        messages.error(request, "Nom d'utilisateur ou mot de passe incorrect.")
    else:
        form = AuthenticationForm()
    return render(request, 'core/connexion.html', {'form': form})


@login_required
def deconnexion(request):
    logout(request)
    messages.info(request, "Vous avez été déconnecté avec succès.")
    return redirect('core:connexion')


# ==========================================
# 2. PROFIL PERSONNEL
# ==========================================
@login_required
def mon_profil(request):
    atelier = get_user_atelier(request.user)
    profil = getattr(request.user, 'profil', None)
    return render(request, 'core/mon_profil.html', {
        'profil': profil,
        'atelier': atelier,
        'style_avatar': _style_avatar(profil.pk) if profil else '',
    })


@login_required
def modifier_profil(request):
    profil = getattr(request.user, 'profil', None)
    if request.method == 'POST':
        form = ProfilForm(request.POST, request.FILES,
                          instance=profil, user=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Votre profil a été mis à jour.")
        else:
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else field
                for err in errors:
                    messages.error(request, f"{label} : {err}")
    return redirect('core:mon_profil')


@login_required
def changer_mot_de_passe(request):
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Votre mot de passe a été modifié avec succès.")
        else:
            for error in form.errors.values():
                messages.error(request, error)
    return redirect('core:mon_profil')


# ==========================================
# 3. DASHBOARD
# ==========================================
@login_required
def dashboard(request):
    if request.user.is_superuser:
        return redirect('saas_admin:superadmin_dashboard')

    atelier = get_user_atelier(request.user)
    if not atelier:
        # Bug d'origine : on renvoyait l'utilisateur vers la page de
        # connexion, qui renvoie l'utilisateur authentifié vers le
        # tableau de bord -> boucle de redirection infinie (le navigateur
        # n'affiche jamais rien). On ferme la session et on explique.
        logout(request)
        messages.error(
            request,
            "Aucun atelier n'est associé à ce compte. Reconnectez-vous "
            "avec un compte membre d'un atelier."
        )
        return redirect('core:connexion')

    aujourdhui = timezone.now().date()

    # ---------- Sélecteur de mois : années 2026-2027 + « Tous les mois » ----------
    valeurs = []
    for annee in (aujourdhui.year + 1, aujourdhui.year):
        for mois_num in range(12, 0, -1):
            valeurs.append(f"{annee}-{mois_num:02d}")
    mois_options = [{"valeur": "TOUT", "label": "Tous les mois"}] + [{
        "valeur": v,
        "label": f"{MOIS_FR[int(v.split('-')[1]) - 1]} {v.split('-')[0]}",
    } for v in valeurs]

    mois_selectionne = request.GET.get('mois') or f"{aujourdhui.year}-{aujourdhui.month:02d}"
    vue_tout = (mois_selectionne == 'TOUT')
    if vue_tout:
        annee_sel, mois_sel = aujourdhui.year, aujourdhui.month
        mois_annee_fr = 'Tous les mois'
    else:
        try:
            annee_sel, mois_sel = (int(x) for x in mois_selectionne.split('-'))
            if not 1 <= mois_sel <= 12:
                raise ValueError
        except (ValueError, TypeError):
            annee_sel, mois_sel = aujourdhui.year, aujourdhui.month
            mois_selectionne = f"{annee_sel}-{mois_sel:02d}"
        mois_annee_fr = f"{MOIS_FR[mois_sel - 1]} {annee_sel}"

    # Navigation ‹ › : mois précédent / suivant (basculera d'année auto).
    mois_pred_num = mois_sel - 1 or 12
    annee_pred = annee_sel if mois_sel > 1 else annee_sel - 1
    mois_suiv_num = mois_sel % 12 + 1
    annee_suiv = annee_sel if mois_sel < 12 else annee_sel + 1
    mois_precedent = f"{annee_pred}-{mois_pred_num:02d}"
    mois_suivant = f"{annee_suiv}-{mois_suiv_num:02d}"
    mois_actuel = f"{aujourdhui.year}-{aujourdhui.month:02d}"
    est_mois_courant = (not vue_tout) and (mois_selectionne == mois_actuel)

    commandes = Commande.objects.filter(atelier=atelier).select_related(
        'client'
    ).prefetch_related(
        'lignes__accessoires_ligne', 'lignes__modele',
        'lignes__employe', 'paiements'
    )

    # ---------- Agrégats de référence (mois vs global) ----------
    revenus_mois = Paiement.objects.filter(
        atelier=atelier,
        date_paiement__year=annee_sel,
        date_paiement__month=mois_sel,
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
    depenses_mois = Depense.objects.filter(
        atelier=atelier,
        date__year=annee_sel,
        date__month=mois_sel,
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')

    # ---------- KPI (filtrés par le mois ; globaux si « Tous les mois ») ----------
    if vue_tout:
        commandes_periode = commandes
        chiffre_affaires = sum((c.prix_net for c in commandes), Decimal('0'))
        total_encaisse = Paiement.objects.filter(atelier=atelier).aggregate(
            Sum('montant'))['montant__sum'] or Decimal('0')
        depenses_periode = Depense.objects.filter(atelier=atelier).aggregate(
            Sum('montant'))['montant__sum'] or Decimal('0')
        revenus_mois, depenses_mois = total_encaisse, depenses_periode
        total_clients = Client.objects.filter(atelier=atelier).count()
        livraisons_semaine = commandes.filter(
            statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
            date_livraison_prevue__gte=aujourdhui,
            date_livraison_prevue__lte=aujourdhui + timedelta(days=7),
        ).count()
    else:
        commandes_periode = commandes.filter(
            date_commande__year=annee_sel, date_commande__month=mois_sel)
        chiffre_affaires = sum((c.prix_net for c in commandes_periode), Decimal('0'))
        total_encaisse = revenus_mois
        total_clients = Client.objects.filter(
            atelier=atelier,
            date_creation__year=annee_sel, date_creation__month=mois_sel,
        ).count()
        livraisons_semaine = commandes.filter(
            statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
            date_livraison_prevue__year=annee_sel,
            date_livraison_prevue__month=mois_sel,
        ).count()

    resultat_mois = revenus_mois - depenses_mois
    reste_a_recouvrer = max(Decimal('0'), chiffre_affaires - total_encaisse)
    pct_encaisse = int(total_encaisse * 100 / chiffre_affaires) if chiffre_affaires > 0 else 0

    nb_commandes = commandes_periode.count()
    commandes_en_cours = commandes_periode.filter(statut='EN_COURS').count()
    commandes_livrees = commandes_periode.filter(statut='LIVRE').count()
    nb_en_retard = sum(1 for c in commandes if c.est_en_retard())

    # ---------- Alertes stock ----------
    pap_rupture = CatalogueModele.objects.filter(
        atelier=atelier, type_modele='PRET_A_PORTER', stock_pret_a_porter=0
    ).count()
    acc_rupture = Accessoire.objects.filter(
        atelier=atelier, stock_disponible=0).count()
    pap_faible = CatalogueModele.objects.filter(
        atelier=atelier, type_modele='PRET_A_PORTER',
        stock_pret_a_porter__gt=0,
        stock_pret_a_porter__lte=F('seuil_alerte'),
    ).count()
    acc_faible = Accessoire.objects.filter(
        atelier=atelier,
        stock_disponible__gt=0,
        stock_disponible__lte=F('seuil_alerte'),
    ).count()
    alertes_stock = pap_rupture + acc_rupture + pap_faible + acc_faible

    # ---------- Équipe ----------
    nb_employes_actifs = Employe.objects.filter(
        atelier=atelier, statut='ACTIF').count()
    coutures_non_attribuees = LigneCommande.objects.filter(
        atelier=atelier,
        type_ligne='COUTURE',
        employe__isnull=True,
        commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
    ).count()

    # ---------- Graphique 6 derniers mois ----------
    chart_data = []
    for i in range(5, -1, -1):
        a, m = annee_sel, mois_sel - i
        while m <= 0:
            m += 12
            a -= 1
        rev = Paiement.objects.filter(
            atelier=atelier, date_paiement__year=a, date_paiement__month=m
        ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
        dep = Depense.objects.filter(
            atelier=atelier, date__year=a, date__month=m
        ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
        chart_data.append({
            'label': MOIS_COURT[m - 1], 'revenus': rev, 'depenses': dep})

    valeurs = [max(d['revenus'], d['depenses']) for d in chart_data]
    max_val = max(valeurs) if valeurs else Decimal('0')
    for d in chart_data:
        h_rev = int(d['revenus'] * 100 / max_val) if max_val > 0 else 0
        h_dep = int(d['depenses'] * 100 / max_val) if max_val > 0 else 0
        d['style_rev'] = f"height: {h_rev}%;"
        d['style_dep'] = f"height: {h_dep}%;"

    # ---------- Répartition par statut ----------
    COULEURS_STATUT = {
        'EN_ATTENTE': '#64748b', 'EN_COURS': '#f59e0b',
        'PRET': '#10b981', 'LIVRE': '#2563eb', 'ANNULE': '#ef4444',
    }
    total_stat = max(nb_commandes, 1)
    repartition = []
    for code, label in Commande.STATUTS:
        n = commandes_periode.filter(statut=code).count()
        pct = int(n * 100 / total_stat)
        couleur = COULEURS_STATUT.get(code, '#6b7280')
        repartition.append({
            'label': label,
            'count': n,
            'style': f"width: {pct}%; background: {couleur};",
        })

    # ---------- Commandes récentes ----------
    commandes_recentes = []
    for c in commandes.order_by('-date_commande', '-id')[:6]:
        commandes_recentes.append({
            'obj': c,
            'est_vente': c.est_vente_directe,
            'nb_lignes': c.nb_lignes,
            'prix_net': c.prix_net,
            'reste': c.reste_a_payer,
            'soldee': c.est_soldee,
        })

    # ---------- Prochaines livraisons ----------
    livraisons_proches = []
    qs_liv = commandes.filter(
        statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET']
    ).order_by('date_livraison_prevue')[:6]
    for c in qs_liv:
        delta = (c.date_livraison_prevue - aujourdhui).days
        premiere = c.lignes.first()
        livraisons_proches.append({
            'obj': c,
            'jour': c.date_livraison_prevue.day,
            'mois': MOIS_COURT[c.date_livraison_prevue.month - 1].upper(),
            'libelle': premiere.libelle if premiere else "—",
            'employe': premiere.nom_employe if premiere else "—",
            'delta': delta,
            'retard': delta < 0,
            'retard_jours': abs(delta),
        })

    return render(request, 'core/accueil.html', {
        'atelier': atelier,
        'mois_annee_fr': mois_annee_fr,
        'mois_options': mois_options,
        'mois_selectionne': mois_selectionne,
        'mois_precedent': mois_precedent,
        'mois_suivant': mois_suivant,
        'mois_actuel': mois_actuel,
        'est_mois_courant': est_mois_courant,
        'vue_tout': vue_tout,
        'chiffre_affaires': chiffre_affaires,
        'total_encaisse': total_encaisse,
        'pct_encaisse': pct_encaisse,
        'reste_a_recouvrer': reste_a_recouvrer,
        'revenus_mois': revenus_mois,
        'depenses_mois': depenses_mois,
        'resultat_mois': resultat_mois,
        'net_mois': resultat_mois,
        'total_clients': total_clients,
        'nb_clients': total_clients,
        'nb_commandes': nb_commandes,
        'commandes_en_cours': commandes_en_cours,
        'commandes_encours': commandes_en_cours,
        'commandes_livrees': commandes_livrees,
        'livraisons_semaine': livraisons_semaine,
        'nb_en_retard': nb_en_retard,
        'alertes_stock': alertes_stock,
        'nb_employes_actifs': nb_employes_actifs,
        'coutures_non_attribuees': coutures_non_attribuees,
        'chart_data': chart_data,
        'repartition': repartition,
        'commandes_recentes': commandes_recentes,
        'livraisons_proches': livraisons_proches,
        'est_admin': _est_admin(request.user),
    })


# ==========================================
# 4. CLIENTS
# ==========================================
@login_required
@droit_requis('clients')
def liste_clients(request):
    atelier = get_user_atelier(request.user)
    query = request.GET.get('q', '').strip()
    genre = request.GET.get('genre', '')
    origine = request.GET.get('origine', '')
    date_debut = request.GET.get('date_debut', '')
    date_fin = request.GET.get('date_fin', '')
    tri = request.GET.get('tri', 'nom')

    clients = Client.objects.filter(atelier=atelier).annotate(
        nb_commandes=Count('commandes', distinct=True),
        nb_mensurations=Count('mensurations', distinct=True),
    )

    if query:
        clients = clients.filter(
            Q(nom__icontains=query) |
            Q(prenom__icontains=query) |
            Q(telephone__icontains=query) |
            Q(email__icontains=query)
        )
    if genre in ['M', 'F']:
        clients = clients.filter(genre=genre)
    if origine:
        clients = clients.filter(origine=origine)
    if date_debut:
        clients = clients.filter(date_creation__date__gte=date_debut)
    if date_fin:
        clients = clients.filter(date_creation__date__lte=date_fin)

    TRIS = {
        'nom': ['nom', 'prenom'],
        'recent': ['-date_creation'],
        'commandes': ['-nb_commandes', 'nom'],
    }
    clients = clients.order_by(*TRIS.get(tri, TRIS['nom']))

    base = Client.objects.filter(atelier=atelier)
    aujourdhui = timezone.now().date()
    debut_mois = aujourdhui.replace(day=1)

    total_clients = base.count()
    nouveaux_mois = base.filter(date_creation__date__gte=debut_mois).count()
    avec_mensurations = base.filter(mensurations__isnull=False).distinct().count()
    actifs = base.filter(
        commandes__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET']
    ).distinct().count()

    paginator = Paginator(clients, 12)
    page_obj = paginator.get_page(request.GET.get('page'))

    rows = []
    for c in page_obj:
        total_paye = Paiement.objects.filter(
            atelier=atelier, commande__client=c
        ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
        derniere = c.commandes.order_by('-date_commande').first()

        rows.append({
            'c': c,
            'initiales': (c.nom[:1] + (c.prenom[:1] if c.prenom else '')).upper() or '?',
            'style_avatar': _style_avatar(c.pk),
            'nb_commandes': c.nb_commandes,
            'nb_mensurations': c.nb_mensurations,
            'total_paye': total_paye,
            'derniere': derniere,
            'actif': c.commandes.filter(
                statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET']).exists(),
        })

    params = request.GET.copy()
    params.pop('page', None)
    querystring = params.urlencode()

    return render(request, 'core/clients_list.html', {
        'rows': rows,
        'clients': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'is_paginated': page_obj.has_other_pages(),
        'query': query,
        'genre_filter': genre,
        'origine_filter': origine,
        'date_debut': date_debut,
        'date_fin': date_fin,
        'tri': tri,
        'total_clients': total_clients,
        'nouveaux_mois': nouveaux_mois,
        'avec_mensurations': avec_mensurations,
        'actifs': actifs,
        'origine_choices': Client.ORIGINE_CHOICES,
        'querystring': querystring,
        'atelier': atelier,
    })


@login_required
@droit_requis('clients')
def ajouter_client(request):
    atelier = get_user_atelier(request.user)
    if request.method == 'POST':
        form = ClientForm(request.POST)
        if form.is_valid():
            client = form.save(commit=False)
            client.atelier = atelier
            client.save()
            messages.success(request, f"Client {client} ajouté avec succès.")
        else:
            messages.error(request, "Veuillez corriger les erreurs du formulaire.")
    return redirect('core:liste_clients')


@login_required
@droit_requis('clients')
def detail_client(request, pk):
    """Fiche client : mensurations groupées par personne + commandes."""
    atelier = get_user_atelier(request.user)
    client = get_object_or_404(Client, pk=pk, atelier=atelier)

    mensurations = client.mensurations.all()

    groupes = {}
    for m in mensurations:
        cle = m.nom_personne
        if cle not in groupes:
            groupes[cle] = {
                'nom': m.nom_personne,
                'lien': m.get_lien_parente_display(),
                'est_client': m.est_pour_client,
                'fiches': [],
            }
        groupes[cle]['fiches'].append(m)

    groupes_tries = sorted(
        groupes.values(), key=lambda g: (not g['est_client'], g['nom']))

    commandes = client.commandes.prefetch_related(
        'lignes__accessoires_ligne', 'paiements'
    ).order_by('-date_commande')

    initiales = (
        client.nom[:1] + (client.prenom[:1] if client.prenom else '')
    ).upper() or '?'

    fiches_json = [{
        'id': m.id,
        'beneficiaire': m.beneficiaire,
        'lien_code': m.lien_parente,
        'est_proche': not m.est_pour_client,
        'genre': m.genre_mesure,
        'unite': m.unite,
        'libelle': m.libelle,
        'donnees': m.donnees or {},
        'url_edit': reverse('core:modifier_mensuration', args=[m.id]),
    } for m in mensurations]

    return render(request, 'core/detail_client.html', {
        'client': client,
        'mensurations': mensurations,
        'groupes_mensurations': groupes_tries,
        'commandes': commandes,
        'liens_parente': Mensuration.LIENS,
        'atelier': atelier,
        'initiales_client': initiales,
        'fiches_json': fiches_json,
        **_ctx_formulaire_commande(atelier),
    })


@login_required
@droit_requis('clients')
def modifier_client(request, pk):
    atelier = get_user_atelier(request.user)
    client = get_object_or_404(Client, pk=pk, atelier=atelier)
    if request.method == 'POST':
        form = ClientForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(request, "Informations du client mises à jour.")
        else:
            messages.error(request, "Erreur lors de la modification du client.")
    return redirect('core:detail_client', pk=client.pk)


@login_required
@droit_requis('clients')
def supprimer_client(request, pk):
    atelier = get_user_atelier(request.user)
    client = get_object_or_404(Client, pk=pk, atelier=atelier)
    if request.method == 'POST':
        client.delete()
        messages.success(request, "Client supprimé.")
        return redirect('core:liste_clients')
    return render(request, 'core/supprimer_client.html', {
        'client': client, 'atelier': atelier,
    })


# ==========================================
# 4bis. MENSURATIONS
# ==========================================
def _extraire_champs_dynamiques(request):
    noms = request.POST.getlist('champ_nom[]')
    valeurs = request.POST.getlist('champ_valeur[]')
    donnees = {}
    for nom, valeur in zip(noms, valeurs):
        nom = (nom or '').strip()
        valeur = (valeur or '').strip()
        if nom and valeur:
            donnees[nom] = valeur
    return donnees


@login_required
@droit_requis('clients')
def ajouter_mensuration(request, client_pk):
    atelier = get_user_atelier(request.user)
    client = get_object_or_404(Client, pk=client_pk, atelier=atelier)

    if request.method == 'POST':
        donnees = _extraire_champs_dynamiques(request)
        unite = request.POST.get('unite', 'cm')
        if unite not in ('cm', 'inch'):
            messages.error(request, "Unité de mesure invalide.")
            return redirect('core:detail_client', pk=client.pk)
        genre = request.POST.get('genre', 'homme')
        pour = request.POST.get('pour', 'client')

        beneficiaire = ''
        lien = 'MOI'
        if pour == 'proche':
            beneficiaire = (request.POST.get('beneficiaire') or '').strip()
            lien = request.POST.get('lien_parente') or 'AUTRE'
            if not beneficiaire:
                messages.error(request, "Indiquez le nom de la personne concernée.")
                return redirect('core:detail_client', pk=client.pk)

        libelle = (request.POST.get('libelle') or '').strip()
        if not libelle:
            libelle = f"Mesures {'Homme' if genre == 'homme' else 'Femme'}"

        if not donnees:
            messages.error(request, "Ajoutez au moins une mesure.")
            return redirect('core:detail_client', pk=client.pk)

        Mensuration.objects.create(
            atelier=atelier,
            client=client,
            beneficiaire=beneficiaire,
            lien_parente=lien,
            genre_mesure=genre,
            unite=unite,
            libelle=libelle,
            donnees=donnees,
        )
        cible = beneficiaire or str(client)
        messages.success(request, f"Mensurations enregistrées pour {cible}.")

    return redirect('core:detail_client', pk=client.pk)


@login_required
@droit_requis('clients')
def modifier_mensuration(request, pk):
    atelier = get_user_atelier(request.user)
    mensuration = get_object_or_404(Mensuration, pk=pk, atelier=atelier)

    if request.method == 'POST':
        donnees = _extraire_champs_dynamiques(request)
        unite = request.POST.get('unite', mensuration.unite)
        if unite not in ('cm', 'inch'):
            messages.error(request, "Unité de mesure invalide.")
            return redirect('core:detail_client', pk=mensuration.client.pk)
        mensuration.unite = unite
        pour = request.POST.get('pour', 'client')

        if pour == 'proche':
            beneficiaire = (request.POST.get('beneficiaire') or '').strip()
            if not beneficiaire:
                messages.error(request, "Indiquez le nom de la personne concernée.")
                return redirect('core:modifier_mensuration', pk=mensuration.pk)
            mensuration.beneficiaire = beneficiaire
            mensuration.lien_parente = request.POST.get('lien_parente') or 'AUTRE'
        else:
            mensuration.beneficiaire = ''
            mensuration.lien_parente = 'MOI'

        libelle = (request.POST.get('libelle') or '').strip()
        if libelle:
            mensuration.libelle = libelle
        mensuration.genre_mesure = request.POST.get('genre', mensuration.genre_mesure)
        if donnees:
            mensuration.donnees = donnees
        mensuration.save()

        messages.success(request, "Mensurations mises à jour.")
        return redirect('core:detail_client', pk=mensuration.client.pk)

    return render(request, 'core/modifier_mensuration.html', {
        'mensuration': mensuration,
        'client': mensuration.client,
        'liens': Mensuration.LIENS,
        'atelier': atelier,
    })


@login_required
@droit_requis('clients')
def supprimer_mensuration(request, pk):
    atelier = get_user_atelier(request.user)
    mensuration = get_object_or_404(Mensuration, pk=pk, atelier=atelier)
    client_pk = mensuration.client.pk
    if request.method == 'POST':
        mensuration.delete()
        messages.success(request, "Mensuration supprimée.")
    return redirect('core:detail_client', pk=client_pk)


@login_required
@droit_requis('clients')
def detail_mensuration(request, pk):
    atelier = get_user_atelier(request.user)
    mensuration = get_object_or_404(Mensuration, pk=pk, atelier=atelier)
    return render(request, 'core/detail_mensuration.html', {
        'mensuration': mensuration,
        'client': mensuration.client,
        'atelier': atelier,
    })


@login_required
@droit_requis('clients')
def mensuration_pdf(request, pk):
    from xhtml2pdf import pisa
    from django.template.loader import render_to_string

    atelier = get_user_atelier(request.user)
    mensuration = get_object_or_404(Mensuration, pk=pk, atelier=atelier)

    logo_uri = _logo_data_uri(atelier)

    # Mesures réparties sur 2 colonnes pour une feuille compacte
    items = list((mensuration.donnees or {}).items())
    demi = (len(items) + 1) // 2
    col_gauche = items[:demi]
    col_droite = items[demi:]

    html = render_to_string('core/mensuration_pdf.html', {
        'mensuration': mensuration,
        'client': mensuration.client,
        'atelier': atelier,
        'date_edition': timezone.now(),
        'logo_uri': logo_uri,
        'col_gauche': col_gauche,
        'col_droite': col_droite,
    }, request=request)

    response = HttpResponse(content_type='application/pdf')
    nom_fichier = f"mensurations_{mensuration.nom_personne}_{mensuration.id}.pdf"
    response['Content-Disposition'] = (
        f'attachment; filename="{nom_fichier.replace(" ", "_")}"')
    if pisa.CreatePDF(html, dest=response).err:
        return HttpResponse("Erreur lors de la génération du PDF.", status=500)
    return response


@login_required
@droit_requis('commandes_voir')
def api_mensurations_client(request, client_pk):
    """API JSON — mensurations d'un client et de ses proches."""
    atelier = get_user_atelier(request.user)
    client = get_object_or_404(Client, pk=client_pk, atelier=atelier)

    mensurations = [{
        'id': m.id,
        'libelle': m.libelle,
        'libelle_complet': m.libelle_complet,
        'nom_personne': m.nom_personne,
        'lien': m.get_lien_parente_display(),
        'lien_code': m.lien_parente,
        'est_proche': not m.est_pour_client,
        'genre': m.genre_mesure,
        'unite': m.unite,
        'nb_mesures': m.nb_mesures,
        'date_prise': m.date_prise.strftime('%d/%m/%Y') if m.date_prise else '',
        'beneficiaire': m.beneficiaire,
        'donnees': m.donnees or {},
        'url_edit': reverse('core:modifier_mensuration', args=[m.id]),
    } for m in client.mensurations.all()]

    return JsonResponse({'mensurations': mensurations})


# ==========================================
# 5. CATALOGUE & ACCESSOIRES
# ==========================================
@login_required
@droit_requis('catalogue')
def liste_modeles(request):
    atelier = get_user_atelier(request.user)

    modeles_couture = CatalogueModele.objects.filter(
        atelier=atelier, type_modele='COUTURE').order_by('nom')
    modeles_pap = CatalogueModele.objects.filter(
        atelier=atelier, type_modele='PRET_A_PORTER').order_by('nom')
    accessoires = Accessoire.objects.filter(
        atelier=atelier).order_by('categorie', 'nom')

    valeur_stock_pap = sum((m.valeur_stock for m in modeles_pap), Decimal('0'))
    valeur_stock_acc = sum((a.valeur_stock for a in accessoires), Decimal('0'))

    pap_rupture = modeles_pap.filter(stock_pret_a_porter=0).count()
    pap_faible = modeles_pap.filter(
        stock_pret_a_porter__gt=0,
        stock_pret_a_porter__lte=F('seuil_alerte'),
    ).count()
    acc_rupture = accessoires.filter(stock_disponible=0).count()
    acc_faible = accessoires.filter(
        stock_disponible__gt=0,
        stock_disponible__lte=F('seuil_alerte'),
    ).count()

    return render(request, 'core/modeles.html', {
        'modeles_couture': modeles_couture,
        'modeles_pap': modeles_pap,
        'accessoires': accessoires,
        'nb_couture': modeles_couture.count(),
        'nb_pap': modeles_pap.count(),
        'nb_accessoires': accessoires.count(),
        'pap_rupture': pap_rupture,
        'pap_faible': pap_faible,
        'acc_rupture': acc_rupture,
        'accessoires_stock_faible': acc_faible,
        'alertes_stock': pap_rupture + pap_faible + acc_rupture + acc_faible,
        'valeur_stock_pap': valeur_stock_pap,
        'valeur_stock_acc': valeur_stock_acc,
        'categories_acc': Accessoire.CATEGORIES,
        'unites_acc': Accessoire.UNITES,
        'atelier': atelier,
    })


def _redir_modeles(tab=None):
    """Redirige vers le catalogue en activant l'onglet voulu (cou/pap/acc)."""
    url = reverse('core:liste_modeles')
    if tab:
        url = url + '?tab=' + tab
    return redirect(url)


@login_required
@droit_requis('catalogue')
def ajouter_accessoire(request):
    atelier = get_user_atelier(request.user)
    if request.method == 'POST':
        form = AccessoireForm(request.POST, request.FILES)
        if form.is_valid():
            acc = form.save(commit=False)
            acc.atelier = atelier
            acc.save()
            if acc.stock_disponible > 0:
                MouvementStock.objects.create(
                    atelier=atelier,
                    type_mouvement='REAPPRO',
                    accessoire=acc,
                    quantite=acc.stock_disponible,
                    stock_avant=0,
                    stock_apres=acc.stock_disponible,
                    auteur=request.user,
                    commentaire="Stock initial à la création",
                )
            messages.success(request, f"Accessoire « {acc.nom} » ajouté.")
        else:
            messages.error(request, "Veuillez corriger les erreurs.")
    return _redir_modeles('acc')


@login_required
@droit_requis('catalogue')
def modifier_accessoire(request, pk):
    atelier = get_user_atelier(request.user)
    acc = get_object_or_404(Accessoire, pk=pk, atelier=atelier)
    if request.method == 'POST':
        stock_avant = acc.stock_disponible
        form = AccessoireForm(request.POST, request.FILES, instance=acc)
        if form.is_valid():
            acc = form.save()
            delta = acc.stock_disponible - stock_avant
            if delta != 0:
                MouvementStock.objects.create(
                    atelier=atelier,
                    type_mouvement='REAPPRO' if delta > 0 else 'INVENTAIRE',
                    accessoire=acc,
                    quantite=delta,
                    stock_avant=stock_avant,
                    stock_apres=acc.stock_disponible,
                    auteur=request.user,
                    commentaire="Ajustement manuel depuis le catalogue",
                )
            messages.success(request, f"Accessoire « {acc.nom} » mis à jour.")
        else:
            messages.error(request, "Erreur lors de la modification.")
    return _redir_modeles('acc')


@login_required
@droit_requis('catalogue')
def supprimer_accessoire(request, pk):
    atelier = get_user_atelier(request.user)
    acc = get_object_or_404(Accessoire, pk=pk, atelier=atelier)
    if request.method == 'POST':
        acc.delete()
        messages.success(request, "Accessoire supprimé.")
    return _redir_modeles('acc')


@login_required
@droit_requis('catalogue')
def ajouter_modele(request):
    atelier = get_user_atelier(request.user)
    tab = None
    if request.method == 'POST':
        form = CatalogueModeleForm(request.POST, request.FILES)
        if form.is_valid():
            modele = form.save(commit=False)
            modele.atelier = atelier
            modele.save()
            if modele.est_pap and modele.stock_pret_a_porter > 0:
                MouvementStock.objects.create(
                    atelier=atelier,
                    type_mouvement='REAPPRO',
                    modele=modele,
                    quantite=modele.stock_pret_a_porter,
                    stock_avant=0,
                    stock_apres=modele.stock_pret_a_porter,
                    auteur=request.user,
                    commentaire="Stock initial à la création",
                )
            messages.success(request, f"Modèle « {modele.nom} » ajouté avec succès.")
            tab = 'pap' if modele.est_pap else 'cou'
        else:
            messages.error(request, "Veuillez corriger les erreurs du formulaire.")
            tab = 'pap' if request.POST.get('type_modele') == 'PRET_A_PORTER' else 'cou'
    return _redir_modeles(tab)


@login_required
@droit_requis('catalogue')
def modifier_modele(request, pk):
    atelier = get_user_atelier(request.user)
    modele = get_object_or_404(CatalogueModele, pk=pk, atelier=atelier)
    tab = 'pap' if modele.est_pap else 'cou'
    if request.method == 'POST':
        stock_avant = modele.stock_pret_a_porter
        form = CatalogueModeleForm(request.POST, request.FILES, instance=modele)
        if form.is_valid():
            modele = form.save()
            delta = modele.stock_pret_a_porter - stock_avant
            if modele.est_pap and delta != 0:
                MouvementStock.objects.create(
                    atelier=atelier,
                    type_mouvement='REAPPRO' if delta > 0 else 'INVENTAIRE',
                    modele=modele,
                    quantite=delta,
                    stock_avant=stock_avant,
                    stock_apres=modele.stock_pret_a_porter,
                    auteur=request.user,
                    commentaire="Ajustement manuel depuis le catalogue",
                )
            messages.success(request, "Modèle mis à jour.")
        else:
            messages.error(request, "Erreur lors de la modification du modèle.")
    return _redir_modeles(tab)


@login_required
@droit_requis('catalogue')
def supprimer_modele(request, pk):
    atelier = get_user_atelier(request.user)
    modele = get_object_or_404(CatalogueModele, pk=pk, atelier=atelier)
    tab = 'pap' if modele.est_pap else 'cou'
    if request.method == 'POST':
        modele.delete()
        messages.success(request, "Modèle supprimé.")
    return _redir_modeles(tab)


# ==========================================
# 6. COMMANDES — HELPERS
# ==========================================
def _extraire_lignes_post(post_data, files_data=None):
    """Extrait les lignes depuis le POST (ligne_count + ligne_i_<champ>)."""
    lignes = []
    count = _to_int(post_data.get('ligne_count', 0), 0)

    for i in range(1, count + 1):
        prefix = f'ligne_{i}_'
        lignes.append({
            'index': i,
            'id': post_data.get(f'{prefix}id', ''),
            'type_ligne': post_data.get(f'{prefix}type', 'COUTURE'),
            'modele_id': post_data.get(f'{prefix}modele_id', ''),
            'description': post_data.get(f'{prefix}description', ''),
            'prix_unitaire': post_data.get(f'{prefix}prix_unitaire', 0),
            'quantite': post_data.get(f'{prefix}quantite', 1),
            'remise_type': post_data.get(f'{prefix}remise_type', ''),
            'remise_valeur': post_data.get(f'{prefix}remise_valeur', 0),
            'client_secondaire_id': post_data.get(f'{prefix}client_secondaire_id', ''),
            'mensuration_id': post_data.get(f'{prefix}mensuration_id', ''),
            'accessoire_id': post_data.get(f'{prefix}accessoire_id', ''),
            'employe_id': post_data.get(f'{prefix}employe_id', ''),
            'accessoires_ids': post_data.getlist(f'{prefix}acc_ids[]'),
            'accessoires_qtes': post_data.getlist(f'{prefix}acc_qtes[]'),
            'accessoires_prix': post_data.getlist(f'{prefix}acc_prix[]'),
        })
    return lignes


def _creer_ligne_couture(atelier, commande, data, ordre, files=None):
    """Crée une LigneCommande de type COUTURE + ses accessoires liés."""
    ligne = LigneCommande(
        atelier=atelier,
        commande=commande,
        type_ligne='COUTURE',
        ordre=ordre,
        prix_unitaire=_to_decimal(data.get('prix_unitaire')),
        quantite=_to_int(data.get('quantite'), 1),
        description=data.get('description', ''),
        remise_type=data.get('remise_type') or None,
        remise_valeur=_to_decimal(data.get('remise_valeur')),
    )

    modele_id = data.get('modele_id')
    if modele_id:
        ligne.modele = CatalogueModele.objects.filter(
            pk=modele_id, atelier=atelier).first()

    client_sec_id = data.get('client_secondaire_id')
    if client_sec_id:
        ligne.client_secondaire = Client.objects.filter(
            pk=client_sec_id, atelier=atelier).first()

    mensuration_id = data.get('mensuration_id')
    if mensuration_id:
        ligne.mensuration = Mensuration.objects.filter(
            pk=mensuration_id, atelier=atelier).first()

    # --- Couturier : spécifique à la ligne, sinon celui de la commande ---
    employe_id = data.get('employe_id')
    if employe_id:
        ligne.employe = Employe.objects.filter(
            pk=employe_id, atelier=atelier).first()
    elif commande.employe_attribue_id:
        ligne.employe_id = commande.employe_attribue_id

    if files:
        idx = data.get('index', ordre)
        cle_tissu = f'ligne_{idx}_photo_tissu'
        cle_modele = f'ligne_{idx}_photo_modele_custom'
        if cle_tissu in files:
            ligne.photo_tissu = files[cle_tissu]
        if cle_modele in files:
            ligne.photo_modele_custom = files[cle_modele]

    ligne.save()

    for acc_id, qte, prix in zip(
        data.get('accessoires_ids', []),
        data.get('accessoires_qtes', []),
        data.get('accessoires_prix', []),
    ):
        if not acc_id:
            continue
        acc = Accessoire.objects.filter(pk=acc_id, atelier=atelier).first()
        if not acc:
            continue
        LigneAccessoire.objects.create(
            atelier=atelier,
            ligne=ligne,
            accessoire=acc,
            quantite=_to_int(qte, 1),
            prix_unitaire=_to_decimal(prix, str(acc.prix_unitaire)),
        )

    return ligne


def _sync_lignes_couture(request, commande, atelier):
    """Ajoute les nouvelles lignes envoyées par le formulaire d'édition."""
    lignes_data = _extraire_lignes_post(request.POST, request.FILES)
    ordre = commande.lignes.count() + 1
    for data in lignes_data:
        _creer_ligne_couture(atelier, commande, data, ordre, request.FILES)
        ordre += 1
    return commande.lignes.count()


def _sync_lignes_commande(request, commande, atelier):
    """Synchronisation complète des lignes de couture (modale de modification) :
    les lignes envoyées avec un id existant sont mises à jour, les autres sont
    créées, celles absentes du formulaire sont supprimées."""
    lignes_data = _extraire_lignes_post(request.POST, request.FILES)
    existantes = {l.pk: l for l in commande.lignes.all()}
    gardees = set()
    ordre = 1
    for data in lignes_data:
        lid = _to_int(data.get('id'), 0)
        ligne = existantes.get(lid) if lid else None
        if ligne is None:
            _creer_ligne_couture(atelier, commande, data, ordre, request.FILES)
            ordre += 1
            continue
        gardees.add(ligne.pk)
        ligne.ordre = ordre
        ligne.prix_unitaire = _to_decimal(data.get('prix_unitaire'))
        ligne.quantite = _to_int(data.get('quantite'), 1)
        ligne.description = data.get('description', '')
        ligne.remise_type = data.get('remise_type') or None
        ligne.remise_valeur = _to_decimal(data.get('remise_valeur'))
        if data.get('modele_id'):
            ligne.modele = CatalogueModele.objects.filter(
                pk=data['modele_id'], atelier=atelier).first()
        if data.get('employe_id'):
            ligne.employe = Employe.objects.filter(
                pk=data['employe_id'], atelier=atelier).first()
        if data.get('mensuration_id'):
            ligne.mensuration = Mensuration.objects.filter(
                pk=data['mensuration_id'], atelier=atelier).first()
        if data.get('client_secondaire_id'):
            ligne.client_secondaire = Client.objects.filter(
                pk=data['client_secondaire_id'], atelier=atelier).first()
        idx = data.get('index', ordre)
        if request.FILES:
            for cle, champ in (
                (f'ligne_{idx}_photo_tissu', 'photo_tissu'),
                (f'ligne_{idx}_photo_modele_custom', 'photo_modele_custom'),
            ):
                if cle in request.FILES:
                    setattr(ligne, champ, request.FILES[cle])
        ligne.save()
        ligne.accessoires_ligne.all().delete()
        for acc_id, qte, prix in zip(
            data.get('accessoires_ids', []),
            data.get('accessoires_qtes', []),
            data.get('accessoires_prix', []),
        ):
            if not acc_id:
                continue
            acc = Accessoire.objects.filter(pk=acc_id, atelier=atelier).first()
            if not acc:
                continue
            LigneAccessoire.objects.create(
                atelier=atelier,
                ligne=ligne,
                accessoire=acc,
                quantite=_to_int(qte, 1),
                prix_unitaire=_to_decimal(prix, str(acc.prix_unitaire)),
            )
        ordre += 1
    for pk, ligne in existantes.items():
        if pk not in gardees:
            ligne.delete()
    return commande.lignes.count()


# ==========================================
# 6bis. COMMANDES — VUES
# ==========================================
def _ctx_formulaire_commande(atelier):
    """Contexte JSON + form du formulaire de commande (modale réutilisable)."""
    clients_data = list(
        Client.objects.filter(atelier=atelier).values(
            'id', 'nom', 'prenom', 'telephone'
        ).order_by('nom', 'prenom')
    )
    catalogue = list(
        CatalogueModele.objects.filter(
            atelier=atelier, type_modele='COUTURE'
        ).values('id', 'nom', 'prix_base', 'type_modele')
    )
    accessoires_data = list(
        Accessoire.objects.filter(atelier=atelier).values(
            'id', 'nom', 'prix_unitaire', 'unite', 'stock_disponible'
        )
    )
    return {
        'form_commande': CommandeForm(atelier=atelier),
        'clients_json': json.dumps(clients_data, default=str),
        'catalogue_json': json.dumps(catalogue, default=str),
        'accessoires_json': json.dumps(accessoires_data, default=str),
        'employes_json': _employes_json(atelier),
    }


@login_required
@droit_requis('commandes_voir')
def liste_commandes(request):
    atelier = get_user_atelier(request.user)
    statut_filter = request.GET.get('statut', '')
    paiement_filter = request.GET.get('paiement', '')
    employe_filter = request.GET.get('employe', '')
    q = request.GET.get('q', '').strip()
    date_debut = request.GET.get('date_debut', '')
    date_fin = request.GET.get('date_fin', '')

    ventes_ids = _ventes_directes_ids(atelier)

    commandes = Commande.objects.filter(atelier=atelier).exclude(
        id__in=ventes_ids
    ).select_related('client', 'employe_attribue').prefetch_related(
        'lignes__accessoires_ligne', 'lignes__modele',
        'lignes__employe', 'paiements'
    ).order_by('-date_commande', '-id')

    if statut_filter:
        commandes = commandes.filter(statut=statut_filter)
    if employe_filter == 'AUCUN':
        commandes = commandes.filter(
            lignes__type_ligne='COUTURE', lignes__employe__isnull=True
        ).distinct()
    elif employe_filter:
        commandes = commandes.filter(
            Q(employe_attribue_id=employe_filter) |
            Q(lignes__employe_id=employe_filter)
        ).distinct()
    if q:
        commandes = commandes.filter(
            Q(code__icontains=q) |
            Q(client__nom__icontains=q) |
            Q(client__prenom__icontains=q) |
            Q(client__telephone__icontains=q)
        )
    if date_debut:
        commandes = commandes.filter(date_commande__gte=date_debut)
    if date_fin:
        commandes = commandes.filter(date_commande__lte=date_fin)

    if paiement_filter == 'soldee':
        commandes = [c for c in commandes if c.est_soldee]
    elif paiement_filter == 'non_soldee':
        commandes = [c for c in commandes if not c.est_soldee]

    toutes = Commande.objects.filter(atelier=atelier).exclude(
        id__in=ventes_ids
    ).prefetch_related('lignes__accessoires_ligne', 'paiements')

    total_ca = sum((c.prix_net for c in toutes), Decimal('0'))
    total_encaisse = Paiement.objects.filter(
        atelier=atelier, commande__in=toutes
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
    total_reste = max(Decimal('0'), total_ca - total_encaisse)
    nb_en_retard = sum(1 for c in toutes if c.est_en_retard())

    nb_non_attribuees = LigneCommande.objects.filter(
        atelier=atelier,
        type_ligne='COUTURE',
        employe__isnull=True,
        commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
    ).count()

    paginator = Paginator(commandes, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    rows = []
    for c in page_obj:
        pct = c.pct_paye
        if c.est_soldee:
            couleur = '#10b981'
        elif pct > 0:
            couleur = '#f59e0b'
        else:
            couleur = '#e11d48'

        employes = c.employes_impliques
        rows.append({
            'c': c,
            'pct': pct,
            'style': f"width: {pct}%; background: {couleur};",
            'premiere_ligne': c.lignes.first(),
            'employes': employes,
            'nom_employes': ', '.join(e.nom_complet for e in employes) or None,
            'manque_attribution': c.nb_lignes_non_attribuees,
            'pct_avancement': c.pct_avancement,
        })


    return render(request, 'core/commandes.html', {
        'rows': rows,
        'commandes': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'statuts': Commande.STATUTS,
        'statut_selected': statut_filter,
        'paiement_filter': paiement_filter,
        'employe_filter': employe_filter,
        'employes': Employe.objects.filter(atelier=atelier, statut='ACTIF'),
        'q': q,
        'date_debut': date_debut,
        'date_fin': date_fin,
        'total_ca': total_ca,
        'total_encaisse': total_encaisse,
        'total_reste': total_reste,
        'nb_en_retard': nb_en_retard,
        'nb_non_attribuees': nb_non_attribuees,
        'atelier': atelier,
        **_ctx_formulaire_commande(atelier),
    })


@login_required
@droit_requis('commandes_creer')
def creer_commande(request):
    """Création d'une commande de COUTURE SUR MESURE uniquement."""
    atelier = get_user_atelier(request.user)

    if request.method != 'POST':
        return redirect('core:liste_commandes')

    form = CommandeForm(request.POST, atelier=atelier)

    if not form.is_valid():
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'errors': form.errors}, status=400)
        for field, errors in form.errors.items():
            for error in errors:
                label = form.fields[field].label if field in form.fields else field
                messages.error(request, f"{label} : {error}")
        return redirect('core:liste_commandes')

    lignes_data = _extraire_lignes_post(request.POST, request.FILES)
    if not lignes_data:
        messages.error(request, "Ajoutez au moins une couture à la commande.")
        return redirect('core:liste_commandes')

    with transaction.atomic():
        commande = form.save(commit=False)
        commande.atelier = atelier
        commande.save()

        ordre = 1
        for data in lignes_data:
            _creer_ligne_couture(atelier, commande, data, ordre, request.FILES)
            ordre += 1

        if commande.nb_lignes == 0:
            transaction.set_rollback(True)
            messages.error(request, "Ajoutez au moins une couture à la commande.")
            return redirect('core:liste_commandes')

        acompte = _to_decimal(form.cleaned_data.get('acompte'))
        if acompte > 0:
            acompte = min(acompte, commande.prix_net)
            Paiement.objects.create(
                atelier=atelier,
                commande=commande,
                montant=acompte,
                mode_paiement=form.cleaned_data.get('acompte_mode') or 'ESPECES',
            )
            messages.success(
                request,
                f"Commande {commande.code} créée avec {commande.nb_lignes} "
                f"couture(s) — acompte de {acompte} {atelier.devise} enregistré."
            )
        else:
            messages.success(
                request,
                f"Commande {commande.code} créée avec {commande.nb_lignes} couture(s)."
            )

        if commande.nb_lignes_non_attribuees:
            messages.warning(
                request,
                f"{commande.nb_lignes_non_attribuees} couture(s) sans couturier "
                f"attribué. Pensez à les affecter."
            )

    return redirect('core:liste_commandes')


@login_required
@droit_requis('commandes_voir')
def detail_commande(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(
        Commande.objects.select_related('client', 'employe_attribue'),
        pk=pk, atelier=atelier)

    lignes = commande.lignes.select_related(
        'modele', 'client_secondaire', 'mensuration', 'employe'
    ).prefetch_related('accessoires_ligne__accessoire').order_by('ordre')

    lignes_data = []
    for l in lignes:
        lignes_data.append({
            'l': l,
            'employe': l.employe,
            'commission': l.commission_due,
            'style_avatar': _style_avatar(l.employe_id) if l.employe_id else '',
        })

    clients_data = list(
        Client.objects.filter(atelier=atelier).values(
            'id', 'nom', 'prenom', 'telephone'
        ).order_by('nom', 'prenom')
    )
    catalogue = list(
        CatalogueModele.objects.filter(
            atelier=atelier, type_modele='COUTURE'
        ).values('id', 'nom', 'prix_base', 'type_modele')
    )
    accessoires_data = list(
        Accessoire.objects.filter(atelier=atelier).values(
            'id', 'nom', 'prix_unitaire', 'unite'
        )
    )

    return render(request, 'core/detail_commande.html', {
        'commande': commande,
        'lignes': lignes,
        'lignes_data': lignes_data,
        'paiements': commande.paiements.all().order_by('date_paiement'),
        'form_paiement': PaiementForm(atelier=atelier),
        'form_commande_modif': CommandeForm(instance=commande, atelier=atelier),
        'modes_paiement': Paiement.MODES_PAIEMENT,
        'etats_travail': LigneCommande.ETATS_TRAVAIL,
        'employes': Employe.objects.filter(atelier=atelier, statut='ACTIF'),
        'total_commissions': commande.total_commissions,
        'marge': commande.marge_apres_commissions,
        'pct_avancement': commande.pct_avancement,
        'reste_int': int(commande.reste_a_payer),
        'prix_net_int': int(commande.prix_net),
        'atelier': atelier,
        **_ctx_formulaire_commande(atelier),
        'commande_edit': {
            'id': commande.pk,
            'code': commande.code,
            'date_livraison': commande.date_livraison_prevue.strftime('%Y-%m-%d')
            if commande.date_livraison_prevue else '',
            'statut': commande.statut,
            'employe_id': commande.employe_attribue_id or '',
            'notes': commande.notes or '',
            'remise_type': commande.remise_type or '',
            'remise_valeur': float(commande.remise_valeur)
            if commande.remise_valeur else 0,
            'url_edit': reverse('core:modifier_commande', args=[commande.pk]),
            'lignes': [{
                'id': l.pk,
                'modele_id': l.modele_id or '',
                'description': l.description or '',
                'prix_unitaire': float(l.prix_unitaire) if l.prix_unitaire else 0,
                'quantite': l.quantite,
                'employe_id': l.employe_id or '',
                'remise_type': l.remise_type or '',
                'remise_valeur': float(l.remise_valeur) if l.remise_valeur else 0,
                'accessoires': [{
                    'id': la.accessoire_id,
                    'qte': la.quantite,
                    'prix': float(la.prix_unitaire) if la.prix_unitaire else 0,
                } for la in l.accessoires_ligne.all()],
            } for l in commande.lignes.all()],
        },
    })


@login_required
@droit_requis('commandes_creer')
def modifier_commande(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:detail_commande', pk=commande.pk)

    form = CommandeForm(request.POST, instance=commande, atelier=atelier)
    if not form.is_valid():
        for field, errors in form.errors.items():
            for error in errors:
                label = form.fields[field].label if field in form.fields else field
                messages.error(request, f"{label} : {error}")
        return redirect('core:detail_commande', pk=commande.pk)

    with transaction.atomic():
        commande = form.save(commit=False)
        commande.date_livraison_effective = (
            request.POST.get('date_livraison_effective') or None
        )
        commande.save()

        # Propage le couturier aux lignes non attribuées
        if commande.employe_attribue_id and request.POST.get('propager_employe'):
            commande.lignes.filter(
                type_ligne='COUTURE', employe__isnull=True
            ).update(employe_id=commande.employe_attribue_id)

        _sync_lignes_commande(request, commande, atelier)

    messages.success(request, f"Commande {commande.code} mise à jour.")
    return redirect('core:detail_commande', pk=commande.pk)


@login_required
@droit_requis('commandes_creer')
def supprimer_commande(request, pk):
    """Supprime une commande et restitue le stock si nécessaire."""
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)

    if request.method == 'POST':
        code = commande.code
        with transaction.atomic():
            if commande.stock_decremente:
                besoins = commande.besoins_stock()
                _appliquer_stock(
                    atelier, besoins, sens=+1,
                    commande=None, auteur=request.user,
                    type_mvt='ANNULATION',
                    commentaire=f"Suppression de la commande {code}",
                )
            commande.delete()
        messages.success(request, f"Commande {code} supprimée — stock restitué.")
        return redirect('core:liste_commandes')

    return render(request, 'core/supprimer_commande.html', {
        'commande': commande, 'atelier': atelier,
    })


@login_required
@droit_requis('commandes_creer')
def ajouter_ligne(request, commande_pk):
    """Ajoute une ou plusieurs coutures à une commande existante."""
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=commande_pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:detail_commande', pk=commande.pk)

    lignes_data = _extraire_lignes_post(request.POST, request.FILES)
    if not lignes_data:
        messages.error(request, "Aucune couture à ajouter.")
        return redirect('core:detail_commande', pk=commande.pk)

    with transaction.atomic():
        ordre = commande.lignes.count() + 1
        for data in lignes_data:
            _creer_ligne_couture(atelier, commande, data, ordre, request.FILES)
            ordre += 1

    messages.success(
        request, f"{len(lignes_data)} couture(s) ajoutée(s) à la commande.")
    return redirect('core:detail_commande', pk=commande.pk)


@login_required
@droit_requis('commandes_creer')
def supprimer_ligne(request, pk):
    atelier = get_user_atelier(request.user)
    ligne = get_object_or_404(LigneCommande, pk=pk, atelier=atelier)
    commande = ligne.commande

    if request.method == 'POST':
        if commande.nb_lignes <= 1:
            messages.error(
                request,
                "Impossible : la commande doit contenir au moins une ligne. "
                "Supprimez la commande entière si nécessaire."
            )
        else:
            with transaction.atomic():
                if commande.stock_decremente and ligne.impacte_stock:
                    genre, obj_id = ligne.cle_stock
                    _appliquer_stock(
                        atelier, {(genre, obj_id): ligne.quantite}, sens=+1,
                        commande=commande, auteur=request.user,
                        type_mvt='ANNULATION',
                        commentaire="Ligne retirée de la commande",
                    )
                ligne.delete()
                for i, l in enumerate(commande.lignes.order_by('ordre'), start=1):
                    if l.ordre != i:
                        l.ordre = i
                        l.save(update_fields=['ordre'])
            messages.success(request, "Ligne supprimée.")

    return redirect('core:detail_commande', pk=commande.pk)


@login_required
@droit_requis('commandes_creer')
def attribuer_ligne(request, pk):
    """Attribue ou réattribue une couture à un employé + change son état."""
    atelier = get_user_atelier(request.user)
    ligne = get_object_or_404(LigneCommande, pk=pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:detail_commande', pk=ligne.commande.pk)

    form = AttributionLigneForm(request.POST, instance=ligne, atelier=atelier)
    if form.is_valid():
        ligne = form.save(commit=False)

        # Horodatage automatique selon l'état
        if ligne.etat_travail == 'EN_COURS' and not ligne.date_debut_travail:
            ligne.date_debut_travail = timezone.now().date()
        if ligne.etat_travail == 'TERMINE' and not ligne.date_fin_travail:
            ligne.date_fin_travail = timezone.now().date()
        if ligne.etat_travail == 'A_FAIRE':
            ligne.date_debut_travail = None
            ligne.date_fin_travail = None

        ligne.save()
        messages.success(
            request,
            f"Couture « {ligne.libelle} » → {ligne.nom_employe} "
            f"({ligne.get_etat_travail_display()})."
        )
    else:
        messages.error(request, "Attribution impossible, vérifiez les champs.")

    return redirect('core:detail_commande', pk=ligne.commande.pk)


@login_required
@droit_requis('paiements')
def ajouter_paiement(request, commande_pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=commande_pk, atelier=atelier)

    if request.method == 'POST':
        montant = _to_decimal(request.POST.get('montant'))
        mode_paiement = request.POST.get('mode_paiement', 'ESPECES')
        reference = request.POST.get('reference_transaction', '').strip()

        if montant <= 0:
            messages.error(request, "Montant invalide.")
            return redirect('core:detail_commande', pk=commande.pk)

        if montant > commande.reste_a_payer:
            montant = commande.reste_a_payer
            messages.warning(
                request,
                f"Montant ajusté au reste à payer : {montant} {atelier.devise}."
            )

        Paiement.objects.create(
            atelier=atelier,
            commande=commande,
            montant=montant,
            mode_paiement=mode_paiement,
            reference_transaction=reference or None,
        )

        commande.refresh_from_db()
        reste = commande.reste_a_payer
        if reste == 0:
            messages.success(
                request,
                f"Paiement de {montant} {atelier.devise} enregistré. "
                f"Commande soldée !"
            )
        else:
            messages.success(
                request,
                f"Paiement de {montant} {atelier.devise} enregistré. "
                f"Reste : {reste} {atelier.devise}."
            )

    return redirect('core:detail_commande', pk=commande.pk)


@login_required
@droit_requis('commandes_creer')
def finaliser_commande(request, pk):
    """
    Solde la commande, la marque livrée, termine les coutures
    et consomme les accessoires rattachés.
    """
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:detail_commande', pk=commande.pk)

    mode_paiement = request.POST.get('mode_paiement', 'ESPECES')
    reference = request.POST.get('reference_transaction', '').strip()
    aujourdhui = timezone.now().date()

    with transaction.atomic():
        if commande.reste_a_payer > 0:
            Paiement.objects.create(
                atelier=atelier,
                commande=commande,
                montant=commande.reste_a_payer,
                mode_paiement=mode_paiement,
                reference_transaction=reference or None,
            )

        # Toutes les coutures passent en terminé
        commande.lignes.filter(
            type_ligne='COUTURE'
        ).exclude(etat_travail='TERMINE').update(
            etat_travail='TERMINE',
            date_fin_travail=aujourdhui,
        )

        # Consommation des accessoires utilisés en atelier
        if not commande.stock_decremente:
            besoins_acc = {}
            for ligne in commande.lignes.prefetch_related('accessoires_ligne'):
                for la in ligne.accessoires_ligne.all():
                    cle = ('ACC', la.accessoire_id)
                    besoins_acc[cle] = besoins_acc.get(cle, 0) + la.quantite
            if besoins_acc:
                _appliquer_stock(
                    atelier, besoins_acc, sens=-1,
                    commande=commande, auteur=request.user,
                    type_mvt='CONSOMMATION',
                    commentaire="Accessoires consommés à la livraison",
                )
                commande.stock_decremente = True

        commande.statut = 'LIVRE'
        commande.date_livraison_effective = aujourdhui
        commande.save()

    total_comm = commande.total_commissions
    if total_comm > 0:
        messages.info(
            request,
            f"Commissions à verser pour cette commande : "
            f"{total_comm} {atelier.devise}."
        )

    messages.success(
        request, f"Commande {commande.code} finalisée et marquée comme livrée !")
    return redirect('core:facture_commande', pk=commande.pk)


# ==========================================
# 6ter. FICHES ATELIER (BON DE TRAVAIL)
# ==========================================
@login_required
@droit_requis('commandes_creer')
def fiche_atelier_pdf(request, pk):
    """Bon de travail : toutes les coutures de la commande avec mensurations."""
    from xhtml2pdf import pisa
    from django.template.loader import render_to_string

    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)

    lignes = commande.lignes.filter(type_ligne='COUTURE').select_related(
        'modele', 'client_secondaire', 'mensuration', 'employe'
    ).prefetch_related('accessoires_ligne__accessoire').order_by('ordre')

    # Filtre optionnel par employé : ?employe=3
    employe_id = request.GET.get('employe')
    employe = None
    if employe_id:
        employe = Employe.objects.filter(pk=employe_id, atelier=atelier).first()
        if employe:
            lignes = lignes.filter(employe=employe)

    html = render_to_string('core/fiche_atelier_pdf.html', {
        'commande': commande,
        'lignes': lignes,
        'employe_filtre': employe,
        'atelier': atelier,
        'date_edition': timezone.now(),
    }, request=request)

    response = HttpResponse(content_type='application/pdf')
    suffixe = f"_{employe.matricule}" if employe else ""
    response['Content-Disposition'] = (
        f'attachment; filename="fiche_atelier_{commande.code}{suffixe}.pdf"'
    )
    if pisa.CreatePDF(html, dest=response).err:
        return HttpResponse("Erreur lors de la génération du PDF.", status=500)
    return response


@login_required
@droit_requis('commandes_creer')
def fiche_ligne_pdf(request, pk):
    """Bon de travail : une seule couture."""
    from xhtml2pdf import pisa
    from django.template.loader import render_to_string

    atelier = get_user_atelier(request.user)
    ligne = get_object_or_404(
        LigneCommande.objects.select_related(
            'commande__client', 'modele', 'mensuration', 'employe'),
        pk=pk, atelier=atelier)

    html = render_to_string('core/fiche_atelier_pdf.html', {
        'commande': ligne.commande,
        'lignes': [ligne],
        'atelier': atelier,
        'date_edition': timezone.now(),
    }, request=request)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = (
        f'attachment; filename="fiche_{ligne.commande.code}_L{ligne.ordre}.pdf"'
    )
    if pisa.CreatePDF(html, dest=response).err:
        return HttpResponse("Erreur lors de la génération du PDF.", status=500)
    return response


# ==========================================
# 7. VENTES DIRECTES
# ==========================================
@login_required
@droit_requis('ventes_directes')
def liste_ventes_directes(request):
    atelier = get_user_atelier(request.user)
    q = request.GET.get('q', '').strip()
    date_debut = request.GET.get('date_debut', '')
    date_fin = request.GET.get('date_fin', '')
    statut_filter = request.GET.get('statut', '')

    ventes = Commande.objects.filter(
        atelier=atelier, id__in=_ventes_directes_ids(atelier)
    ).select_related('client').prefetch_related(
        'lignes__modele', 'lignes__accessoire', 'paiements'
    )

    if q:
        ventes = ventes.filter(
            Q(code__icontains=q) |
            Q(client__nom__icontains=q) |
            Q(client__prenom__icontains=q) |
            Q(client__telephone__icontains=q)
        )
    if date_debut:
        ventes = ventes.filter(date_commande__gte=date_debut)
    if date_fin:
        ventes = ventes.filter(date_commande__lte=date_fin)
    if statut_filter == 'ANNULE':
        ventes = ventes.filter(statut='ANNULE')
    elif statut_filter == 'VALIDE':
        ventes = ventes.exclude(statut='ANNULE')

    ventes = ventes.order_by('-date_commande', '-id')

    toutes = Commande.objects.filter(
        atelier=atelier, id__in=_ventes_directes_ids(atelier)
    ).prefetch_related('lignes', 'paiements')
    valides = [v for v in toutes if v.statut != 'ANNULE']
    annulees = [v for v in toutes if v.statut == 'ANNULE']

    total_ventes = sum((v.prix_net for v in valides), Decimal('0'))
    total_encaisse = Paiement.objects.filter(
        atelier=atelier, commande__in=[v.pk for v in valides]
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')

    aujourdhui = timezone.now().date()
    ventes_jour = [v for v in valides if v.date_commande == aujourdhui]
    total_jour = sum((v.prix_net for v in ventes_jour), Decimal('0'))

    paginator = Paginator(ventes, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    rows = []
    for v in page_obj:
        articles = [l.libelle for l in v.lignes.all()[:3]]
        rows.append({
            'v': v,
            'resume': ' · '.join(articles),
            'nb_lignes': v.nb_lignes,
            'prix_net': v.prix_net,
            'annulee': v.statut == 'ANNULE',
            'paiement': v.paiements.first(),
        })

    pap_data = list(
        CatalogueModele.objects.filter(
            atelier=atelier, type_modele='PRET_A_PORTER'
        ).values('id', 'nom', 'prix_base', 'couleur',
                 'taille_disponible', 'stock_pret_a_porter').order_by('nom')
    )
    acc_data = list(
        Accessoire.objects.filter(atelier=atelier).values(
            'id', 'nom', 'prix_unitaire', 'unite',
            'categorie', 'stock_disponible'
        ).order_by('nom')
    )

    return render(request, 'core/ventes_directes.html', {
        'rows': rows,
        'ventes': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'q': q,
        'date_debut': date_debut,
        'date_fin': date_fin,
        'statut_filter': statut_filter,
        'total_ventes': total_ventes,
        'total_encaisse': total_encaisse,
        'total_jour': total_jour,
        'nb_jour': len(ventes_jour),
        'nb_annulees': len(annulees),
        'total_annulees': sum((v.prix_net for v in annulees), Decimal('0')),
        'nb_total': len(valides),
        'atelier': atelier,
        'form_vente_directe': VenteDirecteForm(),
        'pap_json': json.dumps(pap_data, default=str),
        'acc_json': json.dumps(acc_data, default=str),
    })


@login_required
@droit_requis('ventes_directes')
def creer_vente_directe(request):
    """Encaisse une vente au comptant et décrémente le stock."""
    atelier = get_user_atelier(request.user)

    if request.method != 'POST':
        return redirect('core:liste_ventes_directes')

    form = VenteDirecteForm(request.POST)
    if not form.is_valid():
        for field, errors in form.errors.items():
            for error in errors:
                label = form.fields[field].label if field in form.fields else field
                messages.error(request, f"{label} : {error}")
        return redirect('core:liste_ventes_directes')

    nom_client = (form.cleaned_data.get('nom_client') or '').strip()
    telephone_client = (form.cleaned_data.get('telephone_client') or '').strip()
    mode_paiement = form.cleaned_data['mode_paiement']

    lignes_data = [
        l for l in _extraire_lignes_post(request.POST, request.FILES)
        if l.get('type_ligne') != 'COUTURE'
    ]
    if not lignes_data:
        messages.error(
            request, "Ajoutez au moins un article pour enregistrer la vente.")
        return redirect('core:liste_ventes_directes')

    besoins = _besoins_depuis_post(lignes_data)
    commande = None

    try:
        with transaction.atomic():
            ok, erreurs = _verifier_stock(atelier, besoins)
            if not ok:
                for e in erreurs:
                    messages.error(request, e)
                raise ValueError('stock')

            if nom_client:
                client, _ = Client.objects.get_or_create(
                    atelier=atelier,
                    nom=nom_client,
                    defaults={'telephone': telephone_client or 'N/A'},
                )
            else:
                client, _ = Client.objects.get_or_create(
                    atelier=atelier,
                    nom='Client de passage',
                    defaults={'telephone': 'N/A'},
                )

            commande = Commande(
                atelier=atelier,
                client=client,
                statut='LIVRE',
                date_livraison_prevue=timezone.now().date(),
                date_livraison_effective=timezone.now().date(),
                code=f"VTE-{uuid.uuid4().hex[:6].upper()}",
            )
            commande.save()

            ordre = 1
            for data in lignes_data:
                type_ligne = data.get('type_ligne', 'ACCESSOIRE')
                ligne = LigneCommande(
                    atelier=atelier,
                    commande=commande,
                    type_ligne=type_ligne,
                    ordre=ordre,
                    prix_unitaire=_to_decimal(data.get('prix_unitaire')),
                    quantite=_to_int(data.get('quantite'), 1),
                    remise_type=data.get('remise_type') or None,
                    remise_valeur=_to_decimal(data.get('remise_valeur')),
                )

                modele_id = data.get('modele_id')
                if modele_id:
                    ligne.modele = CatalogueModele.objects.filter(
                        pk=modele_id, atelier=atelier).first()

                accessoire_id = data.get('accessoire_id')
                if accessoire_id and type_ligne == 'ACCESSOIRE':
                    ligne.accessoire = Accessoire.objects.filter(
                        pk=accessoire_id, atelier=atelier).first()

                ligne.save()
                ordre += 1

            if commande.nb_lignes == 0:
                messages.error(request, "Aucun article valide dans cette vente.")
                raise ValueError('vide')

            _appliquer_stock(
                atelier, besoins, sens=-1,
                commande=commande, auteur=request.user,
                type_mvt='VENTE',
                commentaire=f"Vente directe {commande.code}",
            )
            commande.stock_decremente = True
            commande.save(update_fields=['stock_decremente'])

            Paiement.objects.create(
                atelier=atelier,
                commande=commande,
                montant=commande.prix_net,
                mode_paiement=mode_paiement,
            )

    except ValueError:
        return redirect('core:liste_ventes_directes')

    _alerter_stock(request, atelier, besoins)
    messages.success(
        request,
        f"Vente {commande.code} enregistrée — "
        f"{commande.prix_net} {atelier.devise} encaissés."
    )
    return redirect('core:recu_caisse', pk=commande.pk)


@login_required
@droit_requis('ventes_directes')
def annuler_vente_directe(request, pk):
    """Annule une vente et remet les articles en stock."""
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:liste_ventes_directes')

    if commande.est_annulee:
        messages.info(request, f"La vente {commande.code} est déjà annulée.")
        return redirect('core:liste_ventes_directes')

    with transaction.atomic():
        restitue = False
        if commande.stock_decremente:
            besoins = commande.besoins_stock()
            if besoins:
                _appliquer_stock(
                    atelier, besoins, sens=+1,
                    commande=commande, auteur=request.user,
                    type_mvt='ANNULATION',
                    commentaire=f"Annulation de la vente {commande.code}",
                )
                restitue = True
            commande.stock_decremente = False

        commande.statut = 'ANNULE'
        commande.save(update_fields=['statut', 'stock_decremente'])

    if restitue:
        messages.success(
            request,
            f"Vente {commande.code} annulée — les articles ont été remis en stock."
        )
    else:
        messages.success(request, f"Vente {commande.code} annulée.")
    return redirect('core:liste_ventes_directes')


@login_required
@droit_requis('ventes_directes')
def detail_vente_directe(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    return render(request, 'core/detail_vente_directe.html', {
        'commande': commande,
        'lignes': commande.lignes.select_related(
            'modele', 'accessoire'
        ).prefetch_related('accessoires_ligne__accessoire').all(),
        'paiements': commande.paiements.order_by('date_paiement'),
        'mouvements': commande.mouvements_stock.select_related(
            'modele', 'accessoire', 'auteur').all(),
        'atelier': atelier,
    })


# ==========================================
# 7bis. MOUVEMENTS DE STOCK
# ==========================================
@login_required
@droit_requis('catalogue')
def historique_stock(request):
    """Journal complet des entrées / sorties de stock."""
    atelier = get_user_atelier(request.user)
    type_filter = request.GET.get('type', '')
    q = request.GET.get('q', '').strip()

    mouvements = MouvementStock.objects.filter(atelier=atelier).select_related(
        'modele', 'accessoire', 'commande', 'auteur'
    )

    if type_filter:
        mouvements = mouvements.filter(type_mouvement=type_filter)
    if q:
        mouvements = mouvements.filter(
            Q(modele__nom__icontains=q) |
            Q(accessoire__nom__icontains=q) |
            Q(commande__code__icontains=q)
        )

    paginator = Paginator(mouvements, 30)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'core/historique_stock.html', {
        'mouvements': page_obj,
        'page_obj': page_obj,
        'is_paginated': page_obj.has_other_pages(),
        'types': MouvementStock.TYPES,
        'type_filter': type_filter,
        'q': q,
        'atelier': atelier,
    })


@login_required
@droit_requis('catalogue')
def ajuster_stock(request):
    """Réapprovisionnement ou correction d'inventaire manuelle."""
    atelier = get_user_atelier(request.user)

    if request.method != 'POST':
        return _redir_modeles()

    genre = request.POST.get('genre')            # 'PAP' ou 'ACC'
    tab = {'PAP': 'pap', 'ACC': 'acc'}.get(genre)
    obj_id = _to_int(request.POST.get('article_id'), 0)
    quantite = _to_int(request.POST.get('quantite'), 0)
    type_mvt = request.POST.get('type_mouvement', 'REAPPRO')
    commentaire = (request.POST.get('commentaire') or '').strip()

    if genre not in ('PAP', 'ACC') or not obj_id or quantite == 0:
        messages.error(request, "Paramètres d'ajustement invalides.")
        return _redir_modeles(tab)

    obj = _modele_pour_genre(genre).objects.filter(
        pk=obj_id, atelier=atelier).first()
    if not obj:
        messages.error(request, "Article introuvable.")
        return _redir_modeles(tab)

    sens = 1 if quantite > 0 else -1
    qte_abs = abs(quantite)

    if sens < 0 and not obj.stock_suffisant(qte_abs):
        messages.error(
            request,
            f"Impossible de retirer {qte_abs} : stock actuel "
            f"{_stock_actuel(obj, genre)}."
        )
        return _redir_modeles(tab)

    with transaction.atomic():
        _appliquer_stock(
            atelier, {(genre, obj_id): qte_abs}, sens=sens,
            auteur=request.user, type_mvt=type_mvt,
            commentaire=commentaire,
        )

    obj.refresh_from_db()
    messages.success(
        request,
        f"Stock de « {obj.nom} » ajusté : "
        f"{_stock_actuel(obj, genre)} unité(s) disponible(s)."
    )
    return _redir_modeles(tab)


# ==========================================
# 8. REÇUS & FACTURES
# ==========================================
def _logo_data_uri(atelier):
    """Logo de la boutique en data-URI (xhtml2pdf ne charge pas les URL)."""
    if not atelier.logo:
        return ''
    import base64
    import os as _os
    try:
        ext = _os.path.splitext(atelier.logo.name)[1].lower()
        if ext == '.png':
            mime = 'image/png'
        elif ext == '.gif':
            mime = 'image/gif'
        else:
            mime = 'image/jpeg'
        with atelier.logo.open('rb') as f:
            return ('data:' + mime + ';base64,' +
                    base64.b64encode(f.read()).decode('ascii'))
    except Exception:
        return ''


def _lignes_detail(lignes):
    """Libellé / qté / PU / total + accessoires de chaque ligne."""
    detail = []
    for l in lignes:
        lib = l.modele.nom if l.modele else (l.description or 'Confection sur mesure')
        tot = (l.prix_unitaire or 0) * l.quantite
        accs = [(
            la.accessoire.nom,
            la.quantite,
            la.prix_unitaire,
            (la.prix_unitaire or 0) * la.quantite,
        ) for la in l.accessoires_ligne.select_related('accessoire').all()]
        detail.append((lib, l.quantite, l.prix_unitaire, tot, accs))
    return detail


def _rendre_pdf(request, template, contexte, nom_fichier, inline=False):
    from xhtml2pdf import pisa
    from django.template.loader import render_to_string

    html = render_to_string(template, contexte, request=request)
    response = HttpResponse(content_type='application/pdf')
    mode = 'inline' if inline else 'attachment'
    response['Content-Disposition'] = f'{mode}; filename="{nom_fichier}"'
    if pisa.CreatePDF(html, dest=response).err:
        return HttpResponse("Erreur lors de la génération du PDF.", status=500)
    return response


@login_required
@droit_requis('factures')
def recu_caisse(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    return render(request, 'core/recu_caisse.html', {
        'commande': commande,
        'lignes': commande.lignes.prefetch_related(
            'accessoires_ligne__accessoire').all(),
        'paiement': commande.paiements.order_by('date_paiement').first(),
        'atelier': atelier,
        'pdf': False,
    })


@login_required
@droit_requis('factures')
def recu_caisse_pdf(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    return _rendre_pdf(request, 'core/recu_caisse.html', {
        'commande': commande,
        'lignes': commande.lignes.prefetch_related(
            'accessoires_ligne__accessoire').all(),
        'paiement': commande.paiements.order_by('date_paiement').first(),
        'atelier': atelier,
        'pdf': True,
    }, f"recu_caisse_{commande.code}.pdf")


@login_required
@droit_requis('factures')
def recu_paiement(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    return render(request, 'core/recu_paiement.html', {
        'commande': commande,
        'paiement': commande.paiements.order_by('date_paiement').first(),
        'lignes': commande.lignes.prefetch_related(
            'accessoires_ligne__accessoire').all(),
        'atelier': atelier,
        'pdf': False,
    })


@login_required
@droit_requis('factures')
def recu_paiement_pdf(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    lignes = commande.lignes.prefetch_related(
        'accessoires_ligne__accessoire').all()
    return _rendre_pdf(request, 'core/recu_paiement_pdf.html', {
        'commande': commande,
        'paiement': commande.paiements.order_by('date_paiement').first(),
        'lignes': lignes,
        'lignes_detail': _lignes_detail(lignes),
        'atelier': atelier,
        'logo_uri': _logo_data_uri(atelier),
        'date_edition': timezone.now(),
        'pdf': True,
    }, f"recu_{commande.code}.pdf", inline=True)


@login_required
@droit_requis('factures')
def facture_commande(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    return render(request, 'core/facture_commande.html', {
        'commande': commande,
        'paiements': commande.paiements.order_by('date_paiement'),
        'lignes': commande.lignes.prefetch_related(
            'accessoires_ligne__accessoire').all(),
        'atelier': atelier,
        'pdf': False,
    })


@login_required
@droit_requis('factures')
def facture_commande_pdf(request, pk):
    atelier = get_user_atelier(request.user)
    commande = get_object_or_404(Commande, pk=pk, atelier=atelier)
    lignes = commande.lignes.prefetch_related(
        'accessoires_ligne__accessoire').all()
    return _rendre_pdf(request, 'core/facture_commande_pdf.html', {
        'commande': commande,
        'paiements': commande.paiements.order_by('date_paiement'),
        'lignes': lignes,
        'lignes_detail': _lignes_detail(lignes),
        'atelier': atelier,
        'logo_uri': _logo_data_uri(atelier),
        'date_edition': timezone.now(),
        'pdf': True,
    }, f"facture_{commande.code}.pdf", inline=True)


# ==========================================
# 9. PARAMÈTRES & UTILISATEURS
# ==========================================
@login_required
@droit_requis('parametres')
def parametres_view(request):
    """Paramètres de l'atelier + gestion des comptes d'accès."""
    atelier = get_user_atelier(request.user)

    # Garde : cette vue accède directement aux attributs de l'atelier
    # (atelier.DEVISES, AtelierForm(instance=atelier)…). Sans atelier, elle
    # lève une AttributeError. Le super-admin n'a pas d'atelier par conception :
    # il est renvoyé vers le back-office de la plateforme.
    if atelier is None:
        if request.user.is_superuser:
            messages.info(
                request,
                "Les paramètres d'un atelier se règlent depuis la boutique "
                "concernée, dans le back-office de la plateforme."
            )
            return redirect('saas_admin:superadmin_dashboard')
        messages.error(
            request,
            "Aucun atelier n'est associé à votre compte. "
            "Contactez l'administrateur de votre atelier."
        )
        return redirect('core:mon_profil')

    profil = getattr(request.user, 'profil', None)
    est_admin = _est_admin(request.user)

    # Le compte fondateur est masqué : seuls les comptes créés apparaissent
    membres = Profil.objects.filter(
        atelier=atelier, est_fondateur=False
    ).select_related('user', 'cree_par').order_by(
        'role', 'user__first_name', 'user__username')

    if request.method == 'POST' and 'update_atelier' in request.POST:
        if not est_admin:
            messages.error(
                request, "Seul l'administrateur peut modifier les paramètres.")
            return redirect('core:parametres')

        form_atelier = AtelierForm(request.POST, request.FILES, instance=atelier)
        if form_atelier.is_valid():
            form_atelier.save()
            messages.success(request, "Paramètres de l'atelier enregistrés.")
        else:
            for field, errors in form_atelier.errors.items():
                label = form_atelier.fields[field].label
                for err in errors:
                    messages.error(request, f"{label} : {err}")
        return redirect('core:parametres')

    rows = [{'m': m, 'style_avatar': _style_avatar(m.pk)} for m in membres]

    return render(request, 'core/parametres.html', {
        'atelier': atelier,
        'profil': profil,
        'rows': rows,
        'nb_membres': membres.count(),
        'nb_admins': membres.filter(role='ADMIN').count() + 1,
        'roles': Profil.ROLES,
        'descriptions_roles': Profil.DESCRIPTIONS_ROLES,
        'est_admin': est_admin,
        'form_atelier': AtelierForm(instance=atelier),
        'form_user': UtilisateurCreationForm(),
        'devises': atelier.DEVISES,
        'sauvegardes': lister_sauvegardes(atelier),
    })


# ==========================================
# SAUVEGARDE & RESTAURATION DES DONNÉES
# (page Paramètres, onglet Sauvegarde — droit « parametres », ADMIN)
# ==========================================
@login_required
@droit_requis('parametres')
def sauvegarde_creer(request):
    if request.method != 'POST':
        return redirect('core:parametres')
    atelier = get_user_atelier(request.user)
    if atelier is None:
        messages.error(request, "Aucun atelier associé à votre compte.")
        return redirect('core:parametres')
    nom = creer_sauvegarde(atelier)
    messages.success(request, f"Sauvegarde créée : {nom}")
    return redirect('core:parametres')


@login_required
@droit_requis('parametres')
def sauvegarde_telecharger(request, nom):
    atelier = get_user_atelier(request.user)
    chemin = chemin_sauvegarde(atelier, nom) if atelier else None
    if chemin is None:
        messages.error(request, "Sauvegarde introuvable.")
        return redirect('core:parametres')
    return FileResponse(chemin.open('rb'), as_attachment=True, filename=nom)


@login_required
@droit_requis('parametres')
def sauvegarde_supprimer(request):
    if request.method != 'POST':
        return redirect('core:parametres')
    atelier = get_user_atelier(request.user)
    if supprimer_sauvegarde(atelier, request.POST.get('nom', '')):
        messages.success(request, "Sauvegarde supprimée.")
    else:
        messages.error(request, "Sauvegarde introuvable.")
    return redirect('core:parametres')


@login_required
@droit_requis('parametres')
def sauvegarde_restaurer(request):
    if request.method != 'POST':
        return redirect('core:parametres')
    atelier = get_user_atelier(request.user)
    fichier = request.FILES.get('fichier')
    if fichier is None:
        messages.error(request, "Choisissez un fichier de sauvegarde.")
        return redirect('core:parametres')
    if fichier.size > 20 * 1024 * 1024:
        messages.error(request, "Fichier trop volumineux (20 Mo maximum).")
        return redirect('core:parametres')
    ok, message = restaurer_sauvegarde(atelier, fichier.read(), fichier.name)
    if ok:
        messages.success(request, message)
    else:
        messages.error(request, message)
    return redirect('core:parametres')


@login_required
@droit_requis('utilisateurs')
def ajouter_utilisateur(request):
    """Crée un compte d'accès à l'application."""
    atelier = get_user_atelier(request.user)

    if not _est_admin(request.user):
        messages.error(
            request, "Seul l'administrateur peut créer des utilisateurs.")
        return redirect('core:parametres')

    if request.method != 'POST':
        return redirect('core:parametres')

    form = UtilisateurCreationForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            user = form.save()
            Profil.objects.create(
                user=user,
                atelier=atelier,
                role=form.cleaned_data['role'],
                telephone=form.cleaned_data.get('telephone', ''),
                est_fondateur=False,
                cree_par=request.user,
            )
        libelle_role = dict(Profil.ROLES)[form.cleaned_data['role']]
        messages.success(
            request,
            f"Utilisateur « {user.get_full_name() or user.username} » créé "
            f"avec le rôle {libelle_role}."
        )
    else:
        for field, errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            for err in errors:
                messages.error(request, f"{label} : {err}")

    return redirect('core:parametres')


@login_required
@droit_requis('utilisateurs')
def modifier_utilisateur(request, user_id):
    """GET : données JSON pour le modal. POST : enregistre les modifications."""
    atelier = get_user_atelier(request.user)

    if not _est_admin(request.user):
        if request.method == 'GET':
            return JsonResponse(
                {'error': "Action réservée à l'administrateur."}, status=403)
        messages.error(
            request, "Seul l'administrateur peut modifier les utilisateurs.")
        return redirect('core:parametres')

    profil = get_object_or_404(
        Profil, user_id=user_id, atelier=atelier, est_fondateur=False)

    if request.method != 'POST':
        return JsonResponse({
            'id': profil.user_id,
            'first_name': profil.user.first_name,
            'last_name': profil.user.last_name,
            'username': profil.user.username,
            'email': profil.user.email or '',
            'role': profil.role,
            'telephone': profil.telephone or '',
            'actif': profil.actif,
        })

    form = UtilisateurEditionForm(
        request.POST, instance=profil.user, profil=profil)
    if form.is_valid():
        with transaction.atomic():
            form.save()   # met à jour User + Profil
        messages.success(request, f"Compte « {profil.nom_affiche} » mis à jour.")
    else:
        for field, errors in form.errors.items():
            label = form.fields[field].label if field in form.fields else field
            for err in errors:
                messages.error(request, f"{label} : {err}")

    return redirect('core:parametres')


@login_required
@droit_requis('utilisateurs')
def supprimer_utilisateur(request, user_id):
    """Supprime un compte d'accès."""
    atelier = get_user_atelier(request.user)

    if not _est_admin(request.user):
        messages.error(
            request, "Seul l'administrateur peut supprimer des utilisateurs.")
        return redirect('core:parametres')

    profil = get_object_or_404(Profil, user_id=user_id, atelier=atelier)

    if profil.est_fondateur:
        messages.error(request, "Le compte fondateur ne peut pas être supprimé.")
        return redirect('core:parametres')

    if profil.user == request.user:
        messages.error(request, "Vous ne pouvez pas supprimer votre propre compte.")
        return redirect('core:parametres')

    if request.method == 'POST':
        nom = profil.nom_affiche
        profil.user.delete()
        messages.success(request, f"Utilisateur « {nom} » supprimé.")

    return redirect('core:parametres')


# ==========================================
# 10. COMPTABILITÉ / DÉPENSES
# ==========================================
@login_required
@droit_requis('depenses')
def liste_depenses(request):
    atelier = get_user_atelier(request.user)
    mois_selectionne = request.GET.get('mois', '')
    categorie_filtre = request.GET.get('categorie', '')
    q = request.GET.get('q', '').strip()

    aujourdhui = timezone.now().date()

    # ---------- Période analysée ----------
    if mois_selectionne:
        try:
            annee_sel, mois_sel = (int(x) for x in mois_selectionne.split('-'))
            if not 1 <= mois_sel <= 12:
                raise ValueError
        except (ValueError, TypeError):
            annee_sel, mois_sel = aujourdhui.year, aujourdhui.month
            mois_selectionne = ''
    else:
        annee_sel, mois_sel = aujourdhui.year, aujourdhui.month

    libelle_periode = f"{MOIS_FR[mois_sel - 1]} {annee_sel}"

    # ---------- Liste filtrée ----------
    depenses_qs = Depense.objects.filter(atelier=atelier)
    if mois_selectionne:
        depenses_qs = depenses_qs.filter(
            date__year=annee_sel, date__month=mois_sel)
    if categorie_filtre:
        depenses_qs = depenses_qs.filter(categorie=categorie_filtre)
    if q:
        depenses_qs = depenses_qs.filter(libelle__icontains=q)
    depenses_qs = depenses_qs.order_by('-date', '-id')

    total_filtre = depenses_qs.aggregate(
        Sum('montant'))['montant__sum'] or Decimal('0')

    paginator = Paginator(depenses_qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    # ---------- Chiffres de la période ----------
    periode_qs = Depense.objects.filter(
        atelier=atelier, date__year=annee_sel, date__month=mois_sel)
    total_depenses = periode_qs.aggregate(
        Sum('montant'))['montant__sum'] or Decimal('0')
    revenus_mois = Paiement.objects.filter(
        atelier=atelier,
        date_paiement__year=annee_sel,
        date_paiement__month=mois_sel,
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')
    rentabilite = revenus_mois - total_depenses

    # ---------- Mois précédent (comparaison) ----------
    a_prec, m_prec = (annee_sel - 1, 12) if mois_sel == 1 else (annee_sel, mois_sel - 1)
    dep_prec = Depense.objects.filter(
        atelier=atelier, date__year=a_prec, date__month=m_prec
    ).aggregate(Sum('montant'))['montant__sum'] or Decimal('0')

    if dep_prec > 0:
        variation = int((total_depenses - dep_prec) * 100 / dep_prec)
    else:
        variation = 100 if total_depenses > 0 else 0

    # ---------- Répartition par catégorie ----------
    COULEURS_CAT = {
        'ACHAT_MATERIEL': '#2b59c3',
        'SALAIRE':        '#0284c7',
        'LOYER':          '#ea580c',
        'FACTURES':       '#d97706',
        'AUTRE':          '#6b7280',
    }
    ICONES_CAT = {
        'ACHAT_MATERIEL': 'bi-scissors',
        'SALAIRE':        'bi-people-fill',
        'LOYER':          'bi-house-door-fill',
        'FACTURES':       'bi-lightning-charge-fill',
        'AUTRE':          'bi-three-dots',
    }

    repartition = []
    for code, label in Depense.CATEGORIES:
        montant = periode_qs.filter(categorie=code).aggregate(
            Sum('montant'))['montant__sum'] or Decimal('0')
        if montant <= 0:
            continue
        pct = int(montant * 100 / total_depenses) if total_depenses > 0 else 0
        couleur = COULEURS_CAT.get(code, '#6b7280')
        repartition.append({
            'code': code,
            'label': label,
            'montant': montant,
            'pct': pct,
            'couleur': couleur,
            'icone': ICONES_CAT.get(code, 'bi-tag'),
            'style_barre': f"width:{pct}%; background:{couleur};",
            'style_pastille': f"background:{couleur}1a; color:{couleur};",
        })
    repartition.sort(key=lambda r: r['montant'], reverse=True)

    # ---------- Lignes enrichies ----------
    rows = []
    for d in page_obj:
        couleur = COULEURS_CAT.get(d.categorie, '#6b7280')
        rows.append({
            'd': d,
            'couleur': couleur,
            'icone': ICONES_CAT.get(d.categorie, 'bi-tag'),
            'style_icone': f"background:{couleur}1a; color:{couleur};",
            'montant_int': int(d.montant),
        })

    # ---------- Sélecteur de mois ----------
    mois_options = []
    for i in range(12):
        annee, mois_num = aujourdhui.year, aujourdhui.month - i
        while mois_num <= 0:
            mois_num += 12
            annee -= 1
        mois_options.append(
            (f"{annee}-{mois_num:02d}", f"{MOIS_FR[mois_num - 1]} {annee}"))

    params = request.GET.copy()
    params.pop('page', None)
    querystring = params.urlencode()

    return render(request, 'core/liste_depenses.html', {
        'rows': rows,
        'depenses': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'is_paginated': page_obj.has_other_pages(),
        'mois_options': mois_options,
        'mois_selectionne': mois_selectionne,
        'categorie_filtre': categorie_filtre,
        'q': q,
        'categories': Depense.CATEGORIES,
        'libelle_periode': libelle_periode,
        'revenus_mois': revenus_mois,
        'total_depenses': total_depenses,
        'rentabilite': rentabilite,
        'dep_prec': dep_prec,
        'variation': abs(variation),
        'en_hausse': total_depenses > dep_prec,
        'repartition': repartition,
        'total_filtre': total_filtre,
        'nb_filtre': paginator.count,
        'form': DepenseForm(),
        'querystring': querystring,
        'atelier': atelier,
    })


@login_required
@droit_requis('depenses')
def ajouter_depense(request):
    atelier = get_user_atelier(request.user)
    if request.method == 'POST':
        form = DepenseForm(request.POST)
        if form.is_valid():
            depense = form.save(commit=False)
            depense.atelier = atelier
            depense.save()
            return JsonResponse({'success': True})
        return JsonResponse(
            {'success': False, 'error': 'Veuillez vérifier les champs.'}, status=400)
    return JsonResponse(
        {'success': False, 'error': 'Méthode non autorisée.'}, status=405)


@login_required
@droit_requis('depenses')
def modifier_depense(request, pk):
    atelier = get_user_atelier(request.user)
    depense = get_object_or_404(Depense, pk=pk, atelier=atelier)
    if request.method == 'POST':
        form = DepenseForm(request.POST, instance=depense)
        if form.is_valid():
            form.save()
            return JsonResponse({'success': True})
        return JsonResponse(
            {'success': False, 'error': 'Veuillez vérifier les champs.'}, status=400)
    return JsonResponse({
        'id': depense.id,
        'date': depense.date.isoformat(),
        'categorie': depense.categorie,
        'libelle': depense.libelle,
        'montant': str(depense.montant),
    })


@login_required
@droit_requis('depenses')
def supprimer_depense(request, pk):
    atelier = get_user_atelier(request.user)
    depense = get_object_or_404(Depense, pk=pk, atelier=atelier)
    if request.method == 'POST':
        depense.delete()
        messages.success(request, "Dépense supprimée.")
    return redirect('core:liste_depenses')


# ==========================================
# 11. CALENDRIER & ABONNEMENT
# ==========================================
@login_required
@droit_requis('commandes_voir')
def calendrier(request):
    """Agenda mensuel des livraisons prévues."""
    atelier = get_user_atelier(request.user)
    aujourdhui = timezone.now().date()

    try:
        annee = int(request.GET.get('annee', aujourdhui.year))
        mois = int(request.GET.get('mois', aujourdhui.month))
        if not 1 <= mois <= 12:
            raise ValueError
    except (TypeError, ValueError):
        annee, mois = aujourdhui.year, aujourdhui.month

    mois_precedent = (annee - 1, 12) if mois == 1 else (annee, mois - 1)
    mois_suivant = (annee + 1, 1) if mois == 12 else (annee, mois + 1)

    commandes = Commande.objects.filter(
        atelier=atelier,
        statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
        date_livraison_prevue__isnull=False,
    ).select_related('client', 'employe_attribue').prefetch_related(
        'lignes__modele', 'lignes__employe', 'lignes__accessoires_ligne', 'paiements'
    ).order_by('date_livraison_prevue')

    # Filtre par employé : ?employe=3
    employe_filter = request.GET.get('employe', '')
    if employe_filter:
        commandes = commandes.filter(
            Q(employe_attribue_id=employe_filter) |
            Q(lignes__employe_id=employe_filter)
        ).distinct()

    COULEURS = {
        'EN_ATTENTE': ('#fffbeb', '#d97706', '#fde68a'),
        'EN_COURS':   ('#eef2ff', '#4f46e5', '#c7d2fe'),
        'PRET':       ('#ecfdf5', '#059669', '#a7f3d0'),
    }
    RETARD = ('#fef2f2', '#e11d48', '#fecdd3')

    par_jour = {}
    items = []
    for c in commandes:
        d = c.date_livraison_prevue
        en_retard = c.est_en_retard()
        bg, fg, bd = RETARD if en_retard else COULEURS.get(
            c.statut, ('#f3f4f6', '#4b5563', '#e5e7eb'))
        premiere = c.lignes.first()
        employes = c.employes_impliques

        item = {
            'obj': c,
            'jour': d.day,
            'date': d,
            'client': str(c.client),
            'libelle': premiere.libelle if premiere else '—',
            'employe': ', '.join(e.nom_complet for e in employes) or 'Non attribuée',
            'retard': en_retard,
            'delta': (d - aujourdhui).days,
            'retard_jours': abs((d - aujourdhui).days),
            'style_pastille': f"background:{bg}; color:{fg}; border:1px solid {bd};",
            'style_point': f"background:{fg};",
            'prix_net': c.prix_net,
            'reste': c.reste_a_payer,
            'soldee': c.est_soldee,
            'nb_lignes': c.nb_lignes,
            'pct_avancement': c.pct_avancement,
        }
        items.append(item)
        if d.year == annee and d.month == mois:
            par_jour.setdefault(d.day, []).append(item)

    cal.setfirstweekday(cal.MONDAY)
    semaines = []
    for semaine in cal.monthcalendar(annee, mois):
        ligne = []
        for jour in semaine:
            if jour == 0:
                ligne.append({'vide': True})
                continue
            evts = par_jour.get(jour, [])
            date_jour = date(annee, mois, jour)
            ligne.append({
                'vide': False,
                'num': jour,
                'aujourdhui': date_jour == aujourdhui,
                'passe': date_jour < aujourdhui,
                'events': evts[:3],
                'reste': max(0, len(evts) - 3),
                'total': len(evts),
                'a_retard': any(e['retard'] for e in evts),
            })
        semaines.append(ligne)

    du_mois = [i for i in items
               if i['date'].year == annee and i['date'].month == mois]
    en_retard = [i for i in items if i['retard']]
    cette_semaine = [i for i in items if 0 <= i['delta'] <= 7]
    aujourdhui_liste = [i for i in items if i['delta'] == 0]

    return render(request, 'core/calendrier.html', {
        'atelier': atelier,
        'annee': annee,
        'mois': mois,
        'mois_nom': MOIS_FR[mois - 1],
        'prev_annee': mois_precedent[0],
        'prev_mois': mois_precedent[1],
        'next_annee': mois_suivant[0],
        'next_mois': mois_suivant[1],
        'annee_auj': aujourdhui.year,
        'mois_auj': aujourdhui.month,
        'semaines': semaines,
        'jours_semaine': ['Lun', 'Mar', 'Mer', 'Jeu', 'Ven', 'Sam', 'Dim'],
        'liste': sorted(du_mois, key=lambda i: i['date']),
        'nb_mois': len(du_mois),
        'nb_retard': len(en_retard),
        'nb_semaine': len(cette_semaine),
        'nb_aujourdhui': len(aujourdhui_liste),
        'prochaines': sorted(
            [i for i in items if i['delta'] >= 0], key=lambda i: i['date'])[:8],
        'retards': sorted(en_retard, key=lambda i: i['date']),
        'employes': Employe.objects.filter(atelier=atelier, statut='ACTIF'),
        'employe_filter': employe_filter,
    })


def abonnement_bloque(request):
    """Page d'information des boutiques bloquées (abonnement expiré)."""
    atelier = get_user_atelier(request.user)
    infos = infos_expiration(atelier) if atelier else None
    return render(request, 'core/abonnement_bloque.html', {
        'atelier': atelier,
        'infos': infos,
    })


def changer_langue(request):
    """Bascule la langue de l'interface (fr / en) pour la session."""
    langue = request.GET.get('lang', 'fr')
    request.session['langue'] = langue if langue in ('fr', 'en') else 'fr'
    suite = request.GET.get('next') or '/'
    if not suite.startswith('/'):
        suite = '/'
    return redirect(suite)


def landing(request):
    """Racine du site : page publique avec les offres configurées en back-office."""
    if request.user.is_authenticated:
        return redirect('core:dashboard')
    return render(request, 'core/landing.html', {
        'plans': PlanAbonnement.objects.filter(actif=True).order_by('duree_mois', 'prix_mensuel'),
    })


def _duree_jours(plan):
    """Durée d'un plan en jours : 0 = essai 14 j, sinon N × 30 jours."""
    duree = getattr(plan, 'duree_mois', None)
    if duree is None:
        return 14 if plan.prix_mensuel == 0 else 30
    return 14 if duree == 0 else 30 * duree


def _activer_abonnement(atelier, plan):
    """Active / renouvelle l'abonnement d'un atelier (mêmes règles que la
    souscription manuelle) et journalise la transaction SasPay."""
    jours = _duree_jours(plan)
    aujourdhui = timezone.now().date()
    abonnement = getattr(atelier, 'abonnement', None)
    if abonnement is None:
        Abonnement.objects.create(
            atelier=atelier, plan=plan, statut='ACTIF',
            date_fin=aujourdhui + timedelta(days=jours),
        )
    else:
        renouvellement = (
            abonnement.plan_id == plan.id
            and abonnement.statut == 'ACTIF'
            and abonnement.date_fin >= aujourdhui
        )
        if renouvellement:
            abonnement.date_fin = abonnement.date_fin + timedelta(days=jours)
        else:
            abonnement.plan = plan
            abonnement.date_fin = aujourdhui + timedelta(days=jours)
        abonnement.statut = 'ACTIF'
        abonnement.save()


def _journaliser_paiement_saspay(tx):
    """Inscrit l'encaissement dans le journal des abonnements (superadmin)."""
    from saas_admin.models import PaiementAbonnement
    mois = max(1, (getattr(tx.plan, 'duree_mois', 0) or 1))
    PaiementAbonnement.objects.create(
        atelier=tx.atelier,
        montant=Decimal(str(tx.montant)),
        mode=saspay.mode_journal_pour_methode(tx.methode),
        reference=tx.id_saspay or tx.external_reference,
        note=f"Paiement en ligne SasPay — {tx.description or tx.external_reference}",
        mois_couverts=mois if (tx.plan and tx.plan.duree_mois) else 1,
        prolonge=False,  # la prolongation est gérée par le webhook ci-dessus
        enregistre_par=None,
    )


def _finaliser_si_complet(tx, statut_saspay):
    """Si le statut SasPay vaut « SUCCESS »/« PAID » : marque la transaction payée,
    prolonge l'abonnement et journalise — UNE SEULE FOIS (idempotent)."""
    if (statut_saspay in ('SUCCESS', 'PAID') and tx.statut != 'COMPLETED'):
        tx.statut = 'COMPLETED'
        tx.save(update_fields=['statut', 'maj_le'])
        if tx.plan is not None:
            _activer_abonnement(tx.atelier, tx.plan)
        _journaliser_paiement_saspay(tx)
        return True
    return False


def _payer_abonnement_en_ligne(request, atelier, plan, post):
    """Initie un paiement SasPay pour la durée de la formule choisie et
    redirige l'atelier vers la page de checkout.

    Le total = prix mensuel × MOIS PAYÉS — les mois bonus (offerts) ne
    sont JAMAIS facturés (ex. 6 mois = 5 × 15 000 = 75 000 F)."""
    mois = getattr(plan, 'duree_mois', 0) or 0
    if mois == 0 and int(plan.prix_mensuel) > 0:
        # prix_mensuel > 0 avec durée « essai » : on facture 1 mois
        montant = int(plan.prix_mensuel)
    else:
        montant = plan.total_a_payer or int(plan.prix_mensuel)
    devise = saspay.devise_pour_api(atelier.devise)
    ref = f"ABO-{atelier.pk}-{plan.pk}-{uuid.uuid4().hex[:10].upper()}"
    libelle = plan.libelle_bonus
    if libelle:
        description = f"Abonnement {plan.nom} ({libelle}) — {atelier.nom}"
    else:
        description = f"Abonnement {plan.nom} ({plan.duree_libelle}) — {atelier.nom}"
    tx = SasPayTransaction.objects.create(
        atelier=atelier, plan=plan, montant=montant, devise=devise,
        description=description, external_reference=ref,
    )
    base = request.build_absolute_uri('/')
    # return_url : redirection côté navigateur — valable aussi en dev
    # locale. Le webhook (tableau de bord SasPay) n'est joignable qu'en
    # production ; en dev, l'activation se fait au retour (re-vérifiée API).
    return_url = base + 'saspay/retour/'
    try:
        donnees = saspay.creer_checkout(
            amount=montant, currency=devise, description=description,
            external_reference=ref,
            return_url=return_url,
            customer_email=(request.user.email or atelier.email or ''),
            customer_name=(f"{request.user.first_name} {request.user.last_name}".strip()
                           or request.user.username),
        )
    except saspay.SasPayError as e:
        tx.statut = 'FAILED'
        tx.save(update_fields=['statut', 'maj_le'])
        messages.error(
            request,
            "Lancement du paiement impossible : "
            f"{e} Réessayez ou contactez le support."
        )
        return redirect('core:mon_abonnement')
    tx.id_saspay = donnees.get('id', '')
    tx.checkout_url = donnees.get('checkout_url', '')
    tx.save(update_fields=['id_saspay', 'checkout_url', 'maj_le'])
    if not tx.checkout_url:
        messages.error(request, "SasPay n'a pas renvoyé de lien de paiement.")
        return redirect('core:mon_abonnement')
    return redirect(tx.checkout_url)


@login_required
def saspay_retour(request):
    """Retour de l'acheteur après le checkout SasPay.

    Le statut fait foi via le webhook ; on interroge tout de même l'API pour
    donner un retour immédiat si le webhook n'est pas encore arrivé."""
    atelier = request.atelier
    if atelier is None:
        return redirect('core:connexion')
    tx = atelier.transactions_saspay.filter(statut='PENDING').first()
    if tx is None:
        messages.info(request, "Aucun paiement en cours.")
        return redirect('core:mon_abonnement')
    statut = _relire_statut_saspay(tx)
    if statut == 'SUCCESS':
        _finaliser_si_complet(tx, 'SUCCESS')
        messages.success(
            request,
            f"Paiement confirmé ! Votre abonnement "
            f"« {tx.plan.nom if tx.plan else ''} » est actif. Merci."
        )
    elif statut in ('FAILED', 'CANCELLED'):
        tx.statut = 'FAILED'
        tx.save(update_fields=['statut', 'maj_le'])
        messages.error(request, "Le paiement a été annulé ou a échoué.")
    elif statut is None:
        messages.info(
            request,
            "Paiement en cours de confirmation. Il sera validé "
            "automatiquement dès notification de SasPay."
        )
    else:
        messages.info(
            request,
            "Paiement en cours de confirmation. Il sera validé dans "
            "quelques instants — rechargez la page si besoin."
        )
    return redirect('core:mon_abonnement')


def _relire_statut_saspay(tx):
    """Re-vérifie le statut réel d'une transaction PENDING auprès de SasPay.

    Retourne 'SUCCESS' / 'FAILED' ou None en cas d'erreur réseau ou de
    statut encore indéterminé. Deux appels : le statut de la session de
    checkout (rapide), puis la vérification de la transaction si connue.
    """
    if not tx.id_saspay:
        return None
    try:
        st = saspay.statut_session(tx.id_saspay)
        data = st.get('data', {}) or {}
        tstat = (data.get('transaction_status')
                 or data.get('status') or '').upper()
        tid = data.get('transaction_id') or data.get('id') or ''
        if tstat in ('SUCCESS', 'PAID'):
            # Re-vérification ferme via /payments/{id}/verify/ si dispo.
            if tid:
                try:
                    verif = saspay.verifier_paiement(tid)
                    vd = verif.get('data', {}) or {}
                    vstat = (vd.get('status') or '').upper()
                    if vstat == 'SUCCESS':
                        tx.methode = vd.get('network', tx.methode) or tx.methode
                        tx.save(update_fields=['methode', 'maj_le'])
                        return 'SUCCESS'
                    return None  # statut encore provisoire
                except saspay.SasPayError:
                    return None
            return 'SUCCESS'
        if tstat in ('FAILED', 'CANCELLED', 'EXPIRED'):
            return 'FAILED'
        return None
    except saspay.SasPayError:
        return None


from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST


def saspay_retour_inscription(request):
    """Retour navigateur après le paiement SasPay d'une NOUVELLE inscription.

    Vue PUBLIQUE (l'utilisateur ne s'est pas encore connecté) : elle
    s'appuie sur `?ref=` — passée dans l'URL de retour au moment de la
    création de la transaction — pour identifier le bon paiement sans
    session. Elle finalise seulement si SasPay confirme le paiement, puis
    envoie vers la page de connexion avec un message clair. Dans tous les
    cas, le webhook signé fait le travail côté serveur : l'utilisateur ne
    peut obtenir l'accès qu'en payant vraiment.
    """
    ref = request.GET.get('ref', '').strip()
    tx = None
    if ref:
        tx = (SasPayTransaction.objects
              .filter(external_reference=ref).first())
    if tx is None or tx.statut != 'PENDING':
        messages.info(request, "Bienvenue — connectez-vous pour continuer.")
        return redirect('core:connexion')
    statut = _relire_statut_saspay(tx)
    if statut == 'SUCCESS':
        _finaliser_si_complet(tx, 'SUCCESS')
        messages.success(
            request,
            f"Paiement confirmé ! Votre espace « {tx.atelier.nom} » est "
            "actif. Connectez-vous avec vos identifiants.")
    elif statut == 'FAILED':
        tx.statut = 'FAILED'
        tx.save(update_fields=['statut', 'maj_le'])
        messages.error(
            request,
            "Le paiement a été annulé. Connectez-vous puis réglez "
            "l'abonnement depuis « Mon abonnement » pour débloquer "
            "votre espace.")
    else:
        messages.info(
            request,
            "Paiement en cours de confirmation — il sera validé sous "
            "quelques instants. Vous pourrez alors vous connecter.")
    return redirect('core:connexion')

@csrf_exempt
@require_POST
def saspay_webhook(request):
    """Notification de statut SasPay (signée HMAC-SHA256).

    Sécurité : l'en-tête X-Webhook-Signature est vérifié (HMAC sha256 de
    "timestamp.corps" avec le secret du webhook, horodatage ± 5 min) puis
    le statut est confirmé par une relecture côté serveur
    (GET /payments/{id}/verify/) — jamais de confiance au seul payload.
    L'id d'événement évite tout double traitement (rejoue en cas de
    timeout)."""
    corps = request.body
    sig = request.META.get('HTTP_X_WEBHOOK_SIGNATURE', '')
    ts = request.META.get('HTTP_X_WEBHOOK_TIMESTAMP', '')
    if not saspay.signature_valide(corps, sig, ts):
        return HttpResponse('invalid signature', status=401)
    try:
        evt = json.loads(corps.decode('utf-8', errors='replace'))
    except ValueError:
        return HttpResponse('invalid json', status=400)

    if evt.get('event') != 'transaction.success':
        # Autre événement SasPay : on accuse réception sans traiter.
        return JsonResponse({'ok': True, 'ignores': True})
    data = evt.get('data', {}) or {}
    evt_id = evt.get('id', '') or data.get('id', '')
    tid = data.get('id') or ''
    if not tid:
        return HttpResponse('missing id', status=400)

    # Relecture côté serveur : source de vérité pour le statut, la
    # référence externe et le réseau (orange_ml, moov_ml, wave, ...).
    try:
        verif = saspay.verifier_paiement(tid)
    except saspay.SasPayError:
        # 503 => SasPay re-jouera le webhook plus tard.
        return HttpResponse('upstream error', status=503)
    vd = verif.get('data', {}) or {}
    if (vd.get('status') or '').upper() != 'SUCCESS':
        return JsonResponse({'ok': True, 'statut': vd.get('status')})

    ref = vd.get('external_reference', '') or ''
    tx = SasPayTransaction.objects.filter(external_reference=ref).first()
    if tx is None:
        # Paiement inconnu de nous : on répond 200 pour stopper les relances.
        return JsonResponse({'ok': True, 'inconnu': True})
    if tx.evenement_id == evt_id and tx.statut == 'COMPLETED':
        return JsonResponse({'ok': True, 'doublon': True})

    tx.methode = vd.get('network', '') or tx.methode
    tx.evenement_id = evt_id
    tx.save(update_fields=['methode', 'evenement_id', 'maj_le'])
    _finaliser_si_complet(tx, 'SUCCESS')
    return JsonResponse({'ok': True})

@login_required
def mon_abonnement(request):
    """Page « Abonnements & Offres » : abonnement en cours + grille des plans.

    Page de compte (comme mon_profil) : visible par tous les rôles de
    l'atelier. La souscription, elle, est réservée à l'ADMIN (vue
    `souscrire_plan`, droit « parametres »).
    """
    atelier = get_user_atelier(request.user)
    if not atelier:
        messages.warning(request, "Aucun atelier associé à votre compte.")
        return redirect('core:mon_profil')
    abonnement = getattr(atelier, 'abonnement', None)
    aujourdhui = timezone.now().date()
    jours_restants = (abonnement.date_fin - aujourdhui).days if abonnement else None
    return render(request, 'core/abonnements.html', {
        'atelier': atelier,
        'abonnement_actuel': abonnement,
        'jours_restants': jours_restants,
        'abonnement_expire': bool(abonnement) and abonnement.date_fin < aujourdhui,
        'plans': PlanAbonnement.objects.filter(actif=True).order_by('duree_mois', 'prix_mensuel'),
        'aujourdhui': aujourdhui,
        'paiement_en_ligne': saspay.est_actif(),
        'transaction_en_cours': (
            atelier.transactions_saspay.filter(statut='PENDING')
            .select_related('plan').first()
        ),
    })


# Ancienne route /abonnement/expire/ : conservée comme alias pour ne pas
# casser les favoris existants.
abonnement_expire = mon_abonnement


@login_required
@droit_requis('parametres')
def souscrire_plan(request, plan_id):
    """Souscrire (ou renouveler) un abonnement pour l'atelier — ADMIN seul.

    Règles :
      * durée 0 (période d'essai) -> 14 jours, comme à l'inscription ;
      * durée N mois              -> N × 30 jours (30 jours si durée manquante) ;
      * même plan encore actif    -> la date de fin est repoussée (renouvellement) ;
      * changement de plan / expiré -> la période repart d'aujourd'hui.

    Aucun paiement en ligne n'est branché pour l'instant : la souscription
    est enregistrée directement (Orange Money / Wave restent à intégrer).
    """
    if request.method != 'POST':
        return redirect('core:mon_abonnement')
    plan = get_object_or_404(PlanAbonnement, pk=plan_id)
    atelier = request.atelier
    aujourdhui = timezone.now().date()

    # Plan payant + SasPay configuré : on lance le paiement en ligne
    # au lieu d'activer immédiatement. Le webhook finalisera l'abonnement.
    if plan.prix_mensuel > 0 and saspay.est_actif():
        return _payer_abonnement_en_ligne(request, atelier, plan, request.POST)

    duree = getattr(plan, 'duree_mois', None)
    if duree is None:
        jours = 14 if plan.prix_mensuel == 0 else 30
    else:
        jours = 14 if duree == 0 else 30 * duree

    abonnement = getattr(atelier, 'abonnement', None)
    if abonnement is None:
        abonnement = Abonnement(
            atelier=atelier, plan=plan, statut='ACTIF',
            date_fin=aujourdhui + timedelta(days=jours),
        )
    else:
        renouvellement = (
            abonnement.plan_id == plan.id
            and abonnement.statut == 'ACTIF'
            and abonnement.date_fin >= aujourdhui
        )
        debut_periode = abonnement.date_fin if renouvellement else aujourdhui
        abonnement.plan = plan
        abonnement.statut = 'ACTIF'
        abonnement.date_fin = debut_periode + timedelta(days=jours)
    abonnement.save()

    messages.success(
        request,
        'Abonnement « %s » enregistré — valide jusqu\'au %s.' % (
            plan.nom, abonnement.date_fin.strftime('%d/%m/%Y')),
    )
    return redirect('core:mon_abonnement')


# ==========================================
# 12. EMPLOYÉS DE L'ATELIER
# ==========================================
@login_required
@droit_requis('employes')
def liste_employes(request):
    atelier = get_user_atelier(request.user)
    q = request.GET.get('q', '').strip()
    poste_filter = request.GET.get('poste', '')
    statut_filter = request.GET.get('statut', '')

    employes = Employe.objects.filter(atelier=atelier)

    if q:
        employes = employes.filter(
            Q(nom__icontains=q) | Q(prenom__icontains=q) |
            Q(telephone__icontains=q) | Q(matricule__icontains=q) |
            Q(specialites__icontains=q)
        )
    if poste_filter:
        employes = employes.filter(poste=poste_filter)
    if statut_filter:
        employes = employes.filter(statut=statut_filter)

    aujourdhui = timezone.now().date()
    debut_mois = aujourdhui.replace(day=1)

    rows = []
    masse_fixe = Decimal('0')
    total_commissions = Decimal('0')

    for e in employes:
        livrees_mois = LigneCommande.objects.filter(
            employe=e,
            commande__statut='LIVRE',
            commande__date_livraison_effective__gte=debut_mois,
        ).select_related('commande').prefetch_related('accessoires_ligne')

        commissions = sum(
            (e.commission_pour_ligne(l) for l in livrees_mois), Decimal('0'))

        if e.est_actif:
            if e.a_fixe:
                masse_fixe += e.salaire_mensuel
            total_commissions += commissions

        bg, fg, libelle = COULEURS_CHARGE[e.niveau_charge]

        rows.append({
            'e': e,
            'style_avatar': _style_avatar(e.pk),
            'style_charge': f"background:{bg}; color:{fg};",
            'style_barre': f"width:{e.charge_pct}%; background:{fg};",
            'libelle_charge': libelle,
            'nb_en_cours': e.nb_en_cours,
            'nb_retard': e.nb_en_retard,
            'nb_livrees_mois': livrees_mois.count(),
            'commissions_mois': commissions,
        })

    base = Employe.objects.filter(atelier=atelier)
    non_attribuees = LigneCommande.objects.filter(
        atelier=atelier,
        type_ligne='COUTURE',
        employe__isnull=True,
        commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
    ).count()

    return render(request, 'core/employes.html', {
        'rows': rows,
        'total_employes': base.count(),
        'nb_actifs': base.filter(statut='ACTIF').count(),
        'masse_fixe': masse_fixe,
        'total_commissions': total_commissions,
        'masse_totale': masse_fixe + total_commissions,
        'non_attribuees': non_attribuees,
        'postes': Employe.POSTES,
        'statuts_emp': Employe.STATUTS,
        'q': q,
        'poste_filter': poste_filter,
        'statut_filter': statut_filter,
        'form': EmployeForm(),
        'est_admin': _est_admin(request.user),
        'atelier': atelier,
    })


@login_required
@droit_requis('employes')
def ajouter_employe(request):
    atelier = get_user_atelier(request.user)
    if request.method == 'POST':
        form = EmployeForm(request.POST, request.FILES)
        if form.is_valid():
            emp = form.save(commit=False)
            emp.atelier = atelier
            emp.save()
            messages.success(
                request,
                f"Employé « {emp.nom_complet} » ajouté — matricule {emp.matricule}.")
        else:
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else field
                for err in errors:
                    messages.error(request, f"{label} : {err}")
    return redirect('core:liste_employes')


@login_required
@droit_requis('employes')
def detail_employe(request, pk):
    atelier = get_user_atelier(request.user)
    emp = get_object_or_404(Employe, pk=pk, atelier=atelier)

    aujourdhui = timezone.now().date()
    debut_mois = aujourdhui.replace(day=1)

    en_cours = emp.lignes_travail.filter(
        commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET']
    ).select_related('commande__client', 'modele').prefetch_related(
        'accessoires_ligne'
    ).order_by('commande__date_livraison_prevue')

    travaux = []
    for l in en_cours:
        delta = (l.commande.date_livraison_prevue - aujourdhui).days
        travaux.append({
            'l': l,
            'retard': delta < 0,
            'delta': delta,
            'retard_jours': abs(delta),
            'commission': emp.commission_pour_ligne(l),
        })

    livrees = emp.lignes_travail.filter(
        commande__statut='LIVRE'
    ).select_related('commande__client', 'modele').prefetch_related(
        'accessoires_ligne'
    ).order_by('-commande__date_livraison_effective')[:20]

    livrees_mois = emp.lignes_travail.filter(
        commande__statut='LIVRE',
        commande__date_livraison_effective__gte=debut_mois,
    ).prefetch_related('accessoires_ligne')

    commissions_mois = sum(
        (emp.commission_pour_ligne(l) for l in livrees_mois), Decimal('0'))

    # Commissions non encore versées
    non_versees = emp.lignes_travail.filter(
        commande__statut='LIVRE', commission_versee=False
    ).prefetch_related('accessoires_ligne')
    commissions_dues = sum(
        (emp.commission_pour_ligne(l) for l in non_versees), Decimal('0'))

    toutes_livrees = emp.lignes_travail.filter(
        commande__statut='LIVRE').prefetch_related('accessoires_ligne')
    ca_genere = sum((l.prix_net for l in toutes_livrees), Decimal('0'))

    bg, fg, libelle_charge = COULEURS_CHARGE[emp.niveau_charge]

    return render(request, 'core/detail_employe.html', {
        'emp': emp,
        'travaux': travaux,
        'livrees': livrees,
        'nb_en_cours': en_cours.count(),
        'nb_livrees_total': toutes_livrees.count(),
        'nb_livrees_mois': livrees_mois.count(),
        'commissions_mois': commissions_mois,
        'commissions_dues': commissions_dues,
        'net_estime': (emp.salaire_mensuel if emp.a_fixe else Decimal('0'))
                      + commissions_mois,
        'ca_genere': ca_genere,
        'style_avatar': _style_avatar(emp.pk),
        'style_charge': f"background:{bg}; color:{fg};",
        'style_barre': f"width:{emp.charge_pct}%; background:{fg};",
        'libelle_charge': libelle_charge,
        'paies': emp.paies.all()[:12],
        'form': EmployeForm(instance=emp),
        'est_admin': _est_admin(request.user),
        'atelier': atelier,
    })


@login_required
@droit_requis('employes')
def modifier_employe(request, pk):
    atelier = get_user_atelier(request.user)
    emp = get_object_or_404(Employe, pk=pk, atelier=atelier)
    if request.method == 'POST':
        form = EmployeForm(request.POST, request.FILES, instance=emp)
        if form.is_valid():
            form.save()
            messages.success(request, "Fiche employé mise à jour.")
        else:
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else field
                for err in errors:
                    messages.error(request, f"{label} : {err}")
    return redirect('core:detail_employe', pk=emp.pk)


@login_required
@droit_requis('employes')
def supprimer_employe(request, pk):
    atelier = get_user_atelier(request.user)
    emp = get_object_or_404(Employe, pk=pk, atelier=atelier)

    if request.method == 'POST':
        nb_en_cours = emp.nb_en_cours
        if nb_en_cours:
            messages.error(
                request,
                f"Impossible de supprimer : {nb_en_cours} couture(s) en cours. "
                f"Réattribuez-les d'abord ou passez l'employé en « Ne travaille "
                f"plus ici »."
            )
            return redirect('core:detail_employe', pk=emp.pk)

        nom = emp.nom_complet
        emp.delete()
        messages.success(request, f"Employé « {nom} » supprimé.")
        return redirect('core:liste_employes')

    return redirect('core:detail_employe', pk=emp.pk)


@login_required
@droit_requis('employes')
def creer_paie(request, pk):
    """Génère un versement de salaire + la dépense comptable associée."""
    atelier = get_user_atelier(request.user)
    emp = get_object_or_404(Employe, pk=pk, atelier=atelier)

    if request.method != 'POST':
        return redirect('core:detail_employe', pk=emp.pk)

    aujourdhui = timezone.now().date()
    debut = _to_date(request.POST.get('periode_debut'), aujourdhui.replace(day=1))
    fin = _to_date(request.POST.get('periode_fin'), aujourdhui)

    if fin < debut:
        messages.error(request, "La date de fin précède la date de début.")
        return redirect('core:detail_employe', pk=emp.pk)

    primes = _to_decimal(request.POST.get('primes'))
    avances = _to_decimal(request.POST.get('avances'))
    mode = request.POST.get('mode_paiement', 'ESPECES')

    lignes = emp.lignes_travail.filter(
        commande__statut='LIVRE',
        commande__date_livraison_effective__gte=debut,
        commande__date_livraison_effective__lte=fin,
        commission_versee=False,
    ).prefetch_related('accessoires_ligne')

    commissions = sum(
        (emp.commission_pour_ligne(l) for l in lignes), Decimal('0'))
    fixe = emp.salaire_mensuel if emp.a_fixe else Decimal('0')
    nb_pieces = lignes.count()

    if fixe == 0 and commissions == 0 and primes == 0:
        messages.warning(
            request,
            "Rien à verser sur cette période : aucun fixe, aucune commission "
            "en attente, aucune prime."
        )
        return redirect('core:detail_employe', pk=emp.pk)

    with transaction.atomic():
        paie = Paie.objects.create(
            atelier=atelier,
            employe=emp,
            periode_debut=debut,
            periode_fin=fin,
            salaire_fixe=fixe,
            commissions=commissions,
            primes=primes,
            avances=avances,
            nb_pieces=nb_pieces,
            statut='PAYEE',
            date_paiement=aujourdhui,
            mode_paiement=mode,
        )

        # Marque les commissions comme versées
        if nb_pieces:
            LigneCommande.objects.filter(
                pk__in=[l.pk for l in lignes]
            ).update(commission_versee=True)

        Depense.objects.create(
            atelier=atelier,
            date=aujourdhui,
            categorie='SALAIRE',
            libelle=f"Salaire {emp.nom_complet} — {paie.periode_libelle}",
            montant=paie.net_a_payer,
        )

    messages.success(
        request,
        f"Paie enregistrée : {paie.net_a_payer} {atelier.devise} "
        f"versés à {emp.nom_complet} ({nb_pieces} pièce(s))."
    )
    return redirect('core:detail_employe', pk=emp.pk)


@login_required
@droit_requis('employes')
def plan_charge(request):
    """Vue d'équipe : répartition des coutures en cours par employé."""
    atelier = get_user_atelier(request.user)
    aujourdhui = timezone.now().date()

    employes = Employe.objects.filter(
        atelier=atelier, statut='ACTIF').order_by('nom', 'prenom')

    colonnes = []
    total_taches = 0
    total_retards = 0

    for e in employes:
        lignes = e.lignes_travail.filter(
            commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET']
        ).select_related('commande__client', 'modele').order_by(
            'commande__date_livraison_prevue')

        taches = []
        for l in lignes:
            delta = (l.commande.date_livraison_prevue - aujourdhui).days
            retard = delta < 0
            if retard:
                total_retards += 1
            taches.append({
                'l': l,
                'retard': retard,
                'delta': delta,
                'retard_jours': abs(delta),
            })

        total_taches += len(taches)
        bg, fg, libelle = COULEURS_CHARGE[e.niveau_charge]
        colonnes.append({
            'e': e,
            'taches': taches,
            'nb': len(taches),
            'style_avatar': _style_avatar(e.pk),
            'style_charge': f"background:{bg}; color:{fg};",
            'libelle_charge': libelle,
        })

    orphelines = LigneCommande.objects.filter(
        atelier=atelier,
        type_ligne='COUTURE',
        employe__isnull=True,
        commande__statut__in=['EN_ATTENTE', 'EN_COURS', 'PRET'],
    ).select_related('commande__client', 'modele').order_by(
        'commande__date_livraison_prevue')

    nb_orphelines = orphelines.count()
    total_retards += sum(1 for l in orphelines if l.commande.est_en_retard())

    return render(request, 'core/plan_charge.html', {
        'colonnes': colonnes,
        'orphelines': orphelines,
        'nb_orphelines': nb_orphelines,
        'total_taches': total_taches + nb_orphelines,
        'total_retards': total_retards,
        'employes': employes,
        'atelier': atelier,
    })


@login_required
@droit_requis('employes')
def api_employes(request):
    """Liste des employés actifs pour les selects dynamiques."""
    atelier = get_user_atelier(request.user)
    data = [{
        'id': e.id,
        'nom_complet': e.nom_complet,
        'matricule': e.matricule,
        'poste_label': e.get_poste_display(),
        'specialites': e.specialites or '',
        'en_cours': e.nb_en_cours,
        'charge': e.niveau_charge,
        'libelle_charge': COULEURS_CHARGE[e.niveau_charge][2],
    } for e in Employe.objects.filter(
        atelier=atelier, statut='ACTIF').order_by('nom', 'prenom')]
    return JsonResponse({'employes': data})

def _est_admin(user):
    profil = getattr(user, 'profil', None)
    return bool(profil and profil.role == 'ADMIN')


def _peut_comptabilite(user):
    """Admin ou comptable."""
    profil = getattr(user, 'profil', None)
    return bool(profil and profil.role in ('ADMIN', 'COMPTABLE'))


def _peut_production(user):
    """Admin ou gestionnaire : clients, commandes, ventes."""
    profil = getattr(user, 'profil', None)
    return bool(profil and profil.role in ('ADMIN', 'GESTIONNAIRE'))