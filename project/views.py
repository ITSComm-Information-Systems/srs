import warnings
import logging

from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseRedirect, Http404
from django.template import loader

from django.contrib.auth.models import User, Group
from django.conf import settings
from django.views.decorators.csrf import csrf_protect
from django.contrib.auth import login, authenticate, user_logged_in
from django.contrib.auth.decorators import user_passes_test
from django.views.decorators.http import require_http_methods
from django.views.generic import View
from django.contrib.auth import SESSION_KEY, BACKEND_SESSION_KEY
from django.contrib.auth.mixins import PermissionRequiredMixin, LoginRequiredMixin
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.auth import get_user_model
from django import forms
from .forms.fields import Phone, Uniqname
from django.urls import resolve

from ldap3 import Server, Connection, ALL

from rest_framework.authtoken.models import Token

from project.pinnmodels import UmOscAcctsInUseV, UmOscAcctSubscribersV, UmOscDeptProfileV, UmOscAllActiveAcctNbrsV, UmOscAcctChangeInput, UmOscChartfieldV, UmOscAcctChangeRequest, UmOscNameChangeV
from order.models import Chartcom
from oscauth.models import AuthUserDept, AuthUserDeptV, DepartmentSecurityV
from oscauth.utils import get_mc_user
from datetime import datetime, date, timedelta
from django.contrib.auth.decorators import login_not_required, permission_required, login_required
from django.db.models import F
from pages.models import Page
from pages.utils import style_bulletins
from project.integrations import MCommunity

import json
from django.http import JsonResponse

import os, requests, time
from django.db.models import indexes, Max
from django.db import connections
from django import db

from django.core.mail import EmailMessage
from django.conf import settings

logger = logging.getLogger(__name__)

@login_not_required
def homepage(request):

	notices = Page.objects.get(permalink='/notices')
	notices.bodytext = style_bulletins(notices.bodytext)

	template = loader.get_template('home.html')

	context = {
		'title': 'Welcome to the Service Request System',
		'notices': notices,
	}
	return HttpResponse(template.render(context, request))

def handle_custom_404(request, exception):
	return render(request, '404.html', status=404)

def handle_custom_500(request):
	return render(request, '404.html', status=500)

def get_version(request):

	commit_hash = os.getenv("OPENSHIFT_BUILD_COMMIT")

	if not commit_hash:
		return JsonResponse({"error": "No commit found"}, status=500)
	
	GITHUB_REPO = "ITSComm-Information-Systems/srs"

	url = f"https://api.github.com/repos/{GITHUB_REPO}/commits/{commit_hash}"

	resp = requests.get(url)

	if resp.status_code != 200:
		return HttpResponse(
            resp.text,
            status=resp.status_code,
            content_type="application/json"
        )

	return JsonResponse(resp.json(), safe=False)

@login_required
@require_http_methods(["POST"])
def chatbot_message(request):
	# Chat messages arrive from srs_chatbot.js as JSON: {"query": "..."}.
	try:
		payload = json.loads(request.body.decode('utf-8'))
	except (UnicodeDecodeError, json.JSONDecodeError):
		return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

	if not isinstance(payload, dict):
		return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

	query = str(payload.get('query', '')).strip()
	if not query:
		return JsonResponse({'error': 'Please enter a message.'}, status=400)

	# Maizey credentials and tuning values stay server-side in environment-backed settings.
	maizey = getattr(settings, 'MAIZEY', {})
	base_url = maizey.get('BASE_URL', '').rstrip('/')
	project_pk = maizey.get('PROJECT_ID')
	token = maizey.get('TOKEN')
	max_message_length = maizey.get('MAX_MESSAGE_LENGTH', 2000)
	rate_limit_count = maizey.get('RATE_LIMIT_COUNT', 20)
	rate_limit_seconds = maizey.get('RATE_LIMIT_SECONDS', 300)
	timeout = (
		maizey.get('CONNECT_TIMEOUT', 3.05),
		maizey.get('READ_TIMEOUT', 20),
	)

	if not base_url or not project_pk or not token:
		return JsonResponse({'error': 'Chatbot integration is not configured.'}, status=503)

	if len(query) > max_message_length:
		return JsonResponse({'error': f'Message must be {max_message_length} characters or fewer.'}, status=400)

	# Lightweight per-session throttling to reduce accidental or repeated rapid requests.
	now = time.time()
	request_times = [
		request_time for request_time in request.session.get('maizey_request_times', [])
		if now - request_time < rate_limit_seconds
	]
	if len(request_times) >= rate_limit_count:
		return JsonResponse({'error': 'Please wait a moment before sending another message.'}, status=429)
	request_times.append(now)
	request.session['maizey_request_times'] = request_times

	headers = {
		'accept': 'application/json',
		'Authorization': f'Bearer {token}',
		'Content-Type': 'application/json',
	}

	# Store the Maizey conversation id in the Django session so follow-up messages keep context.
	conversation_pk = request.session.get('maizey_conversation_pk')
	conversation_response = None
	message_response = None
	try:
		if not conversation_pk:
			conversation_url = f'{base_url}/projects/{project_pk}/conversation/'
			conversation_response = requests.post(conversation_url, headers=headers, json={}, timeout=timeout)
			conversation_response.raise_for_status()
			conversation_pk = conversation_response.json().get('pk')

			if not conversation_pk:
				return JsonResponse({'error': 'Unable to start a chat conversation.'}, status=502)

			request.session['maizey_conversation_pk'] = conversation_pk

		# Send only the user's message to Maizey; the browser never receives token or conversation id.
		message_url = f'{base_url}/projects/{project_pk}/conversation/{conversation_pk}/messages/'
		message_response = requests.post(message_url, headers=headers, json={'query': query}, timeout=timeout)
		message_response.raise_for_status()
		message = message_response.json()
	except ValueError:
		logger.exception(
			'Maizey chatbot JSON parse failed. project_id=%s has_conversation=%s',
			project_pk,
			bool(conversation_pk),
		)
		return JsonResponse({'error': 'The chatbot service is unavailable right now.'}, status=502)
	except requests.RequestException as exc:
		response = getattr(exc, 'response', None) or message_response or conversation_response
		status_code = getattr(response, 'status_code', None)
		body_preview = ''
		if response is not None:
			body_preview = (response.text or '').replace('\n', ' ')[:300]

		logger.warning(
			'Maizey chatbot upstream request failed. project_id=%s has_conversation=%s status=%s error=%s body_preview=%s',
			project_pk,
			bool(conversation_pk),
			status_code,
			type(exc).__name__,
			body_preview,
		)
		return JsonResponse({'error': 'The chatbot service is unavailable right now.'}, status=502)

	return JsonResponse({
		'response': message.get('response', ''),
	})

def unity_login(request):
	from project.models import Unity
	from cryptography.fernet import Fernet
	from pages.models import Page
	from django.template import Template, RequestContext

	#try:
	phone_list = []
	fernet = Fernet(settings.UNITY_KEY)
	for rec in Unity.objects.filter(username=request.user.username):
		text_password = fernet.decrypt(rec.temp_password.encode('ascii')).decode()
		phone_list.append({'username': rec.username,
				'temp_pin': rec.temp_pin,
				'text_password': text_password,
				'phone_number': rec.phone_number})

	if len(phone_list) == 0:
		message = f'Password not found for user: { request.user.username }'
	else:
		message = None

	page = Page.objects.get(permalink='unity')
	template = Template(page.bodytext)
	context = RequestContext(
	    request,
        {
			'title': 'Unity Credentials',
            'phone_list': phone_list,
			'message': message,
        },
    )
	return HttpResponse(template.render(context))



@permission_required(('oscauth.can_order'), raise_exception=True)
def chartchangeoptions(request):
	template = loader.get_template('chartchangeoptions.html')
	notice = Page.objects.get(permalink='/ccr/home')
	context = {
		'title': 'Chartfield Change Request',
		'notice': notice,
	}
	return HttpResponse(template.render(context, request))


@permission_required(('oscauth.can_order'), raise_exception=True)
def chartchange(request):
	# Check for currently-running bill cycle
	curr = connections['pinnacle'].cursor()
	running = curr.callfunc('UM_OSC_UTIL_K.UM_IS_BILL_RUNNING_F', str)
	curr.close()

	if running == 'Y':
		template = loader.get_template('billingcycle.html')
		context = {
			'title': 'Chartfield Change Request',
		}
		return HttpResponse(template.render(context, request))

	# Not currently billing
	template = loader.get_template('chartchange.html')

	# Find initial department
	if request.user.has_perm('oscauth.can_report_all'):
		user_depts = UmOscDeptProfileV.objects.filter(deptid__iregex=r'^[0-9]*$').annotate(dept=F('deptid')).order_by('deptid')
	else:
		user_depts = DepartmentSecurityV.objects.filter(srs_role__in=['Department Manager', 'Orderer', 'Proxy'],username=request.user.username)
		#user_depts = AuthUserDept.get_order_departments(request.user.id)

	# Get notice
	notice = Page.objects.get(permalink='/ccr')
	context = {
		'title': 'Chartfield Change Request',
		'deptids': user_depts,
		'choose_cf_template': 'choose_cf.html',
		'choose_users_template': 'choose_users.html',
		'assign_new_template': 'assign_new.html',
		'review_submit_template': 'review_submit.html',
		'notice': notice
	}

	return HttpResponse(template.render(context, request))

@permission_required(('oscauth.can_order'), raise_exception=True)
def chartchangedept(request):
	# Check for currently-running bill cycle
	curr = connections['pinnacle'].cursor()
	running = curr.callfunc('UM_OSC_UTIL_K.UM_IS_BILL_RUNNING_F', str)
	curr.close()

	if running == 'Y':
		template = loader.get_template('billingcycle.html')
		context = {
			'title': 'Chartfield Change Request',
		}
		return HttpResponse(template.render(context, request))

	# Not currently billing
	template = loader.get_template('chartchangedept.html')

	# Find initial department
	if request.user.has_perm('oscauth.can_report_all'):
		user_depts = UmOscDeptProfileV.objects.filter(deptid__iregex=r'^[0-9]*$').annotate(dept=F('deptid')).order_by('deptid')
	else:
		user_depts = AuthUserDept.get_order_departments(request.user.id)

	# Get notice
	notice = Page.objects.get(permalink='/ccr')
	context = {
		'title': 'Chartfield Change Request (external department)',
		'deptids': user_depts,
		'all_dept': UmOscDeptProfileV.objects.filter(deptid__iregex=r'^[0-9]*$').annotate(dept=F('deptid')).order_by('deptid'),
		'choose_cf_dept_template': 'choose_cf_dept.html',
		'choose_users_dept_template': 'choose_users_dept.html',
		'assign_new_dept_template': 'assign_new_dept.html',
		'review_submit_dept_template': 'review_submit_dept.html',
		'notice': notice
	}

	return HttpResponse(template.render(context, request))

@permission_required(('oscauth.can_order'), raise_exception=True)
def managerapproval(request):
	id = request.GET.get("id")
	batch_info = UmOscAcctChangeRequest.objects.filter(batch=id).values('approved_by','rejected_by','date_added')[0]
	dept = UmOscAcctChangeRequest.objects.filter(batch=id)[0].new_dept_full_name.split()[0]
	allowed_mgr = list(AuthUserDept.objects.filter(dept=dept, group_id__in=[3, 4]).values_list('user_id', flat=True))

	date = batch_info['date_added']
	acceptor = batch_info['approved_by']
	rejector = batch_info['rejected_by']
	if (acceptor == '') and (rejector == ''):
		status = 'not_reviewed'
	else:
		status=''

	if ((request.user.id in allowed_mgr) or (request.user.is_superuser)):
		template = loader.get_template('managerapproval.html')
		context = {
			"title": "Manager Approval Form",
			'allowed_mgr': request.user.username,
			"status": status,
			"date": date,
			'acceptor': acceptor,
			'rejector': rejector,
			}
		return HttpResponse(template.render(context, request))
	else:
		template = loader.get_template('403.html')
		context = {"title": "Manager Approval Form"}
		return HttpResponse(template.render(context, request))

@permission_required(('oscauth.can_order'), raise_exception=True)
def managerapprovalinit(request):

	# Check for currently-running bill cycle
	curr = connections['pinnacle'].cursor()
	running = curr.callfunc('UM_OSC_UTIL_K.UM_IS_BILL_RUNNING_F', str)
	curr.close()

	if running == 'Y':
		template = loader.get_template('billingcycle.html')
		context = {
			'title': 'Chartfield Change Request',
		}
		return HttpResponse(template.render(context, request))

	id = request.GET.get("id")

	data = list(UmOscAcctChangeRequest.objects.filter(batch=id).values())
	return JsonResponse(data, safe=False)

@permission_required(('oscauth.can_order'), raise_exception=True)
def managerapprovalsubmit(request):
	post = request.POST
	status = post.get('status')
	id = post.get('request_id')
	change_row = UmOscAcctChangeRequest.objects.filter(batch=id)
	phone = list(change_row.values_list('user_defined_id', flat=True))
	approver = post.get('approver')
	uniqname = post.get('uniqname')
	
	if status == 'accepted':
		change_row.update(approved_by=approver)

		for x in change_row:
			new_entry = UmOscAcctChangeInput(
				uniqname = uniqname,
				user_defined_id = x.user_defined_id,
				mrc_account_number = x.mrc_account_number,
				toll_account_number = x.toll_account_number,
				local_account_number = x.local_account_number,
				date_added=date.today(),
				date_processed=None,
				messages=None,
				request_no=None,
				approved_by=approver
				)

			new_entry.save()

		# Add record to Pinnacle
		curr = connections['pinnacle'].cursor()
		datetime_added = date.today()
		curr.callproc('UM_CHANGE_ACCTS_BY_SUBSCRIB_K.UM_UPDATE_SUBSCRIB_FROM_WEB_P',[uniqname, datetime_added])
		curr.close()

		# # After Pinnacle is updated, send email
		subject = "Your Chartfield Change Request was approved"

		body = '''
Hello {uniqname}, 

Your chartfield change request for:
{phone}
 was approved by {approver}. '''.format(uniqname = uniqname, phone = phone, approver = approver)
		
		email_list = [uniqname + '@umich.edu']

		email = EmailMessage(
			subject = subject,
			body = body,
			from_email = 'srs@umich.edu',
			to = email_list,
			)

	elif status == 'rejected':
		change_row.update(rejected_by=approver)

		subject = "Your Chartfield Change Request was denied"

		body = '''
Hello {uniqname}, 

Your chartfield change request for:
 {phone} 
was denied by {approver}. '''.format(uniqname = uniqname, phone = phone, approver = approver)

		if post.get('rejectmessage')!='':
			body += 'The following message was included: ' + post.get('rejectmessage')
		
		email_list = [uniqname + '@umich.edu']

		email = EmailMessage(
			subject = subject,
			body = body,
			from_email = 'srs@umich.edu',
			to = email_list,
			)

	email.send()
	
	return JsonResponse({"success": True})

# Gives new chartfields when user changes department on page 1
# url chartchange/ajax/
@permission_required(('oscauth.can_order'), raise_exception=True)
def change_dept_1(request):
	selected_dept = request.GET.get('deptids', None)
	selected_dept = selected_dept.split(' - ')[0]

	# Find chartfield nickname
	chartcoms = Chartcom.objects.all()
	nicknames = {c.account_number:c.name for c in chartcoms}

	# Return all departments as options
	cf_options = list(UmOscAcctsInUseV.objects.filter(deptid=selected_dept).order_by('account_number').values())
	for i in cf_options:
		i['nickname']=nicknames.get(i["account_number"],'')
		db = UmOscAllActiveAcctNbrsV.objects.filter(account_number=i["account_number"])
		if db:
			i["short_code"] = db[0].short_code
			
	return JsonResponse(cf_options, safe=False)


# Gives new chartfields when user changes department on page 3
# url chartchangedept/ajax/
@permission_required(('oscauth.can_order'), raise_exception=True)
def change_dept_3(request):
	selected_dept = request.GET.get('deptids', None)
	# Get list of chartfields+shortcodes from department
	cf_options = dict(UmOscChartfieldV.objects.filter(deptid=selected_dept).values_list('chartfield','short_code'))
	chartcoms = Chartcom.objects.filter(dept=selected_dept)
	# add_chartcoms = UmOscChartfieldV.objects.filter(deptid=deptid)
	account_numbers = [c.account_number for c in chartcoms]
	results=[]
	for num in account_numbers:
		results.append({'account_number':num,'short_code':cf_options.get(num,'')})
	return JsonResponse(results, safe=False)


# Finds chartfield data when user changes chartfield
@permission_required(('oscauth.can_order'), raise_exception=True)
def get_cf_data(request):
	selected_cf = request.GET.get('selected', None)
	cf_data = list(UmOscAcctsInUseV.objects.filter(account_number=selected_cf).values())
	
	if not cf_data:
		cf_data = {'fund': 'missing'}
	return JsonResponse(cf_data, safe=False)


# Finds users for selected chartfield
# chartchange/update-table/
@permission_required(('oscauth.can_order'), raise_exception=True)
def get_users(request):
	# selected_cf = request.GET.get('selected', None).split(" ")[0]
	selected_cf = request.GET.get('selected', None)
	# Get info for selected chartfield
	cf = UmOscAcctsInUseV.objects.filter(account_number=selected_cf).values()
	if cf:
		cf = cf[0]
	else:
		cf = {}
	
	# Get users
	cf_users = UmOscAcctSubscribersV.objects.filter(chartcom=cf.get("account_number", "")).order_by('user_defined_id')
	users = []
	for c in cf_users:
		user = {
			'user_defined_id':c.user_defined_id,
			'building':c.building,
			'toll_charged':c.toll_charged,
			'mrc_charged':c.mrc_charged,
			'local_charged':c.local_charged,
			'selected': False
		}
		if request.method == 'POST':
			user['selected'] = request.POST.get('select' + c.user_defined_id)
		users.append(user)
	return JsonResponse(users, safe=False)

# Submits change to database
@permission_required(('oscauth.can_order'), raise_exception=True)
def submit(request):
	template = loader.get_template('submitted.html')

	for key, value in request.POST.items():
		# Format of 'string' is user_defined_id//mrc_chartfield//toll_chartfield//local_chartfield
		string = request.POST.get(key)
		if '/' in string:
			strings = string.split('//')
			# Set toll and local to MRC if non-phone type
			if strings[2] == 'N/A':
				strings[2] = strings[1]
				strings[3] = strings[1]
			new_entry = UmOscAcctChangeInput(
				uniqname=request.user.username,
				user_defined_id=strings[0],
				mrc_account_number=strings[1],
				toll_account_number=strings[2],
				local_account_number=strings[3],
				date_added=date.today(),
				date_processed=None,
				messages=None,
				request_no=None)
			new_entry.save()

	# Add record to Pinnacle
	curr = connections['pinnacle'].cursor()
	uniqname = request.user.username
	datetime_added = date.today()
	curr.callproc('UM_CHANGE_ACCTS_BY_SUBSCRIB_K.UM_UPDATE_SUBSCRIB_FROM_WEB_P',[uniqname, datetime_added])
	curr.close()

	context = {
		'title': 'Chartfield Change',
	}

	return HttpResponse(template.render(context, request))


# Submits user request to table, sends email to manager
@permission_required(('oscauth.can_order'), raise_exception=True)
def submit_new(request):
	template = loader.get_template('submitteddept.html')
	# Changes per userid, lists
	user_defined_id = request.POST.getlist('user_id_form') # phone number
	building = request.POST.getlist('building_form')
	mrc_account_number = request.POST.getlist('mrc_form')
	toll_account_number = request.POST.getlist('toll_form')
	local_account_number = request.POST.getlist('local_form')

	# Same for all userids
	batch = UmOscAcctChangeRequest.objects.count() # batch id
	old_chartfield = request.POST.get('old_chartfield_form')
	new_chartfield = request.POST.get('new_chartfield_form')
	manager_url = settings.SITE_URL+"/managerapproval/?id=" + str(batch)
	user_full_name = request.POST.get('user_full_name_form')
	new_dept_full_name = request.POST.get('new_dept_full_name_form')
	rows = request.POST.get('num_rows')
	optional_message = request.POST.get('optional_message')
	if (optional_message != '') & (optional_message != None):
		message = "Included message: " + optional_message
	else:
		message = ""

	
	for row in range(int(rows)+1):
		new_entry = UmOscAcctChangeRequest(
			uniqname=request.user.username,
			user_defined_id=user_defined_id[row],
			building=building[row],
			mrc_account_number=mrc_account_number[row],
			toll_account_number=toll_account_number[row],
			local_account_number=local_account_number[row],
			old_dept_full_name=request.POST.get('old_dept_full_name_form'),
			old_dept_mgr=request.POST.get('old_dept_mgr_form'),
			old_chartfield=old_chartfield,
			old_shortcode=request.POST.get('old_shortcode_form'),
			user_full_name=user_full_name,
			new_dept_full_name=new_dept_full_name,
			new_dept_mgr=request.POST.get('new_dept_mgr_form'),
			new_chartfield=new_chartfield,
			new_shortcode=request.POST.get('new_shortcode_form'),
			optional_message=request.POST.get('optional_message'),
			date_added=date.today(),
			new_dept_mgr_uniqname=request.POST.get('new_dept_mgr_uniqname_form'),
			old_dept_mgr_uniqname=request.POST.get('old_dept_mgr_uniqname_form'),
			batch=batch)
		new_entry.save()

	# Get manager and proxy emails
	dept = new_dept_full_name.split()[0]
	allowed_mgr = list(AuthUserDept.objects.filter(dept=dept, group_id__in=[3, 4]).values_list('user_id', flat=True))

	email_list = []
	for id in allowed_mgr:
		email_list.append(User.objects.get(id=id).email)

	subject = "SRS Chartfield Change Request"

	body = '''
Hello, 

{first} {last} from another department has requested to change a chartfield from {old_chartfield} to {new_chartfield}, which you have permissions over, for the following:
{user_defined_id}
You may approve or deny this request here: {manager_url}. {message}

Thank you!'''.format(
		first = user_full_name.split(", ")[1],
		last = user_full_name.split(", ")[0],
		user_defined_id = str(user_defined_id),
		old_chartfield = old_chartfield,
		new_chartfield = new_chartfield, 
		manager_url = manager_url,
		message=message,
	)

	email = EmailMessage(
		subject = subject,
		body = body,
		from_email = 'srs@umich.edu',
		to = email_list,
		)

	email.send()

	context = {
		'title': 'Chartfield Change',
	}

	return HttpResponse(template.render(context, request))


class NameChange(PermissionRequiredMixin, View):
	permission_required = 'oscauth.can_report'

	def post(self, request):

		errors = []
		messages = []

		subscriber_id = self.request.POST.get('subscriber')

		uniqname = self.request.POST.get('uniqname')
		if uniqname:
			user = get_mc_user(uniqname)
			if user:
				with connections['pinnacle'].cursor() as cursor:
					result = cursor.callproc('um_osc_util_k.um_update_subscriber_name_p',  [subscriber_id, str(user.givenName), '', str(user.umichDisplaySn), str(user.mail)])
					messages = ['Name updated successfully.']
			else:
				errors = ['Please enter a valid uniqname']

		authorized_departments = list(AuthUserDeptV.objects.filter(user=self.request.user, codename='can_report').values_list('dept', flat=True))
		phone_list = UmOscNameChangeV.objects.filter(deptid__in=authorized_departments)
		helptext = Page.objects.get(permalink=f'/namechangeh')

		return render(request, 'namechange.html', 
            {'title': 'Name Change',
			'errors': errors,
			'messages': messages,
			'uniqname': uniqname,
			'phone_list': phone_list,
			'helptext': helptext,
            'subscriber_id': subscriber_id})

	def get(self, request):
		helptext = Page.objects.get(permalink=f'/namechangeh')
		authorized_departments = list(AuthUserDeptV.objects.filter(user=self.request.user, codename='can_report').values_list('dept', flat=True))
		phone_list = UmOscNameChangeV.objects.filter(deptid__in=authorized_departments)

		return render(request, 'namechange.html', 
            {'title': 'Name Change',
			 'helptext': helptext,
			 'phone_list': phone_list,})


class TokenView(LoginRequiredMixin, View):

	def post(self, request):

		group_id = request.POST.get('groupID')
		if group_id:
			user_id = int(group_id)
		else:
			user_id = self.request.user.id

		Token.objects.filter(user_id=user_id).delete()
		token = Token.objects.create(user_id=user_id)
		return redirect("/api/token")  

	def get(self, request):

		def email_local_part(email: str) -> str:
			return (email or "").split("@", 1)[0].strip().lower()
		
		token = Token.objects.filter(user=self.request.user).first()
		help_page = Page.objects.get(permalink='/apihelp')
		group_list = MCommunity().get_group_email_set(self.request.user.username)

		service_accounts = (
			User.objects
			.filter(username__startswith='rest.')
			.select_related('auth_token')  # pulls token if present, None if not
		)

		allowed_accounts = [
		u for u in service_accounts
		if email_local_part(u.email) in group_list
		]

		return render(request, 'api_token.html',  {'token': token, 'service_accounts': allowed_accounts, 'helppage': help_page})


@permission_required(('oscauth.can_order'), raise_exception=True)
def get_uniqname(request):
	uniqname = request.GET.get('uniqname', None)

	user = get_mc_user(uniqname)
	if user:

		employee = False
		for role in user.umichInstRoles:
			if 'Staff' in role or 'Faculty' in role or 'SponsoredAffiliate' in role:
				employee = True
				break

		if not employee:
			r = {'message': 'User is not faculty, staff or sponsored affiliate.'}
		else:
			r = {'name': user.displayName[0]}

	else:
		r = {'message': 'Uniqname not found.'}

	return JsonResponse(r, safe=False)
