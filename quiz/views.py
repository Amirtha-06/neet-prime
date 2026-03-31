from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from .forms import UserEditForm
from django.contrib import messages
import os
import json
import re
import hashlib
from groq import Groq
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_GET
from django.db.models import Avg, Sum, F, FloatField, ExpressionWrapper
from django.utils import timezone
from .models import Subject, QuestionLog, TestResult, Chapter

# Groq Client Initialization
client = Groq(api_key=os.getenv('GROQ_API_KEY'))

def get_question_hash(question_text):
    """Generate a stable SHA-256 hash for repeat prevention."""
    normalized_text = ' '.join(question_text.lower().split())
    return hashlib.sha256(normalized_text.encode('utf-8')).hexdigest()

def fetch_ai_questions(chapters, difficulty, count=15):
    """Fetch AI questions and extraction using Regex for robustness."""
    prompt = (
        f"Generate exactly {count} NEET-standard MCQs. "
        f"Subject context: {', '.join(chapters)}. "
        f"Difficulty: {difficulty}. "
        "Return ONLY a valid JSON array of objects."
    )
    
    schema = "\nSchema: [{'question': 'string', 'options': ['A', 'B', 'C', 'D'], 'correct_answer': 'string', 'explanation': 'string', 'subject': 'string (Physics/Chemistry/Biology)', 'chapter': 'string'}]"
    
    try:
        completion = client.chat.completions.create(
            model="llama-3.3-70b-versatile", 
            messages=[
                {"role": "system", "content": "You are a JSON generator. Do not include any introductory or concluding text. Return only a valid JSON array of objects."},
                {"role": "user", "content": prompt + schema}
            ],
            temperature=0.7
        )
        response_text = completion.choices[0].message.content.strip()
        
        # Advanced JSON extraction using Regex
        match = re.search(r'\[.*\]', response_text, re.DOTALL)
        if match:
            clean_json = match.group(0)
            return json.loads(clean_json)
        
        return json.loads(response_text)
    except Exception as e:
        print(f"AI Extraction Error: {e}")
        return []

@csrf_exempt
@login_required
@require_POST
def generate_quiz(request):
    """API view to generate unique quiz questions based on specific chapters."""
    try:
        data = json.loads(request.body)
        chapter_names = data.get('chapter_names', [])
        difficulty = data.get('difficulty', 'Medium')
        count = int(data.get('count', 15))
        
        if not chapter_names:
            return JsonResponse({"error": "No chapters selected."}, status=400)
            
        questions = fetch_ai_questions(chapter_names, difficulty, count)
        
        if not questions:
            return JsonResponse({"error": "Neural engine failed to stabilize data."}, status=500)

        chapters_db = Chapter.objects.filter(name__in=chapter_names).select_related('subject')
        primary_subject = chapters_db.first().subject if chapters_db.exists() else None
        
        test_result = TestResult.objects.create(
            user=request.user,
            subject=primary_subject,
            score=0,
            total_questions=len(questions),
            difficulty=difficulty,
            questions_data=questions
        )
        if chapters_db.exists():
            test_result.chapters_covered.set(chapters_db)
            
        # Build mapping to override LLM hallucinations
        ch_to_subj = {c.name.lower(): c.subject.name for c in chapters_db}
        unique_subjects = list(set(ch_to_subj.values()))

        # Stabilize and map question data
        for q in questions:
            q_text = q.get('question_text') or q.get('question')
            q['question_text'] = q_text
            
            # Enforce strict subject assignment
            ai_ch = str(q.get('chapter', '')).lower()
            resolved_subject = None
            
            for db_ch, db_subj in ch_to_subj.items():
                if db_ch in ai_ch or ai_ch in db_ch:
                    resolved_subject = db_subj
                    q['chapter'] = db_ch.title()
                    break
                    
            if not resolved_subject:
                if len(unique_subjects) == 1:
                    resolved_subject = unique_subjects[0]
                else:
                    resolved_subject = primary_subject.name if primary_subject else "Uncategorized"
            
            q['subject'] = resolved_subject
            
            # REPAIR: Ensure explanation is preserved or provided a fallback
            q['explanation'] = q.get('explanation') or q.get('reasoning') or "Review NCERT scientific context for deep processing."
            
            if 'answer' in q and 'correct_answer' not in q:
                q['correct_answer'] = q['answer']
            
            # REPAIR: Calculate the correct letter mapping using robust regex pattern matching
            options = q.get('options', [])
            correct_text = str(q.get('correct_answer', "")).strip()
            
            if len(correct_text) == 1 and correct_text.upper() in ['A', 'B', 'C', 'D']:
                q['correct_letter'] = correct_text.upper()
            else:
                q['correct_letter'] = "?"
                for idx, opt in enumerate(options):
                    opt_str = str(opt).strip()
                    # Strip "A) " or "A. " safely
                    clean_opt = re.sub(r'^[A-D][\.\)]\s*', '', opt_str, flags=re.IGNORECASE).strip().lower()
                    clean_ans = re.sub(r'^[A-D][\.\)]\s*', '', correct_text, flags=re.IGNORECASE).strip().lower()
                    
                    if clean_opt == clean_ans or clean_opt in clean_ans or clean_ans in clean_opt:
                        q['correct_letter'] = chr(65 + idx)
                        break

            q_hash = get_question_hash(q_text)
            QuestionLog.objects.create(
                user=request.user,
                subject=primary_subject or Subject.objects.first(),
                question_hash=q_hash
            )

        # REPAIR: Persist the stabilized questions to the database
        test_result.questions_data = questions
        test_result.save()
                
        return JsonResponse({"questions": questions, "test_id": test_result.id}, status=200)

    except json.JSONDecodeError:
        return JsonResponse({"error": "Payload corruption."}, status=400)
    except Exception as e:
        return JsonResponse({"error": f"An error occurred: {str(e)}"}, status=500)

@csrf_exempt
@login_required
@require_POST
def submit_quiz_score(request):
    """API view to finalize performance analytics."""
    try:
        data = json.loads(request.body)
        test_id = data.get('test_id')
        score = data.get('score')
        
        test_result = TestResult.objects.get(id=test_id, user=request.user)
        test_result.score = score
        test_result.user_answers = data.get('answers')
        test_result.save()
        
        return JsonResponse({"status": "success"}, status=200)
    except TestResult.DoesNotExist:
        return JsonResponse({"error": "Invalid diagnostic marker."}, status=404)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)

@login_required
def study_materials_view(request):
    """Renders the library of NCERT and supplemental texts."""
    return render(request, 'quiz/study_materials.html', {'hide_sidebar': False})

@login_required
def result_detail(request, test_id):
    """Detailed review page with AI-driven analysis."""
    try:
        test = TestResult.objects.get(id=test_id, user=request.user)
    except TestResult.DoesNotExist:
        return redirect('dashboard')

    questions = test.questions_data or []
    user_answers = test.user_answers or []
    labels = ['A', 'B', 'C', 'D']
    
    processed_results = []
    recalculated_score = 0
    
    for i, q in enumerate(questions):
        # NEW: Handle possible dict structure in user_answers (from quiz.html payload)
        ans_entry = user_answers[i] if i < len(user_answers) else {}
        
        # Original text values required for the AI Explanation prompt
        user_choice = ans_entry.get('selected_answer', "Unanswered") if isinstance(ans_entry, dict) else "Unanswered"
        correct_answer = q.get('correct_answer', "Data Missing")
        
        # REPAIR: Bulletproof Scoring Logic
        user_letter = ans_entry.get('selected_letter', "?") if isinstance(ans_entry, dict) else "?"
        correct_letter = ans_entry.get('correct_letter', "!") if isinstance(ans_entry, dict) else q.get('correct_letter', "!")
        
        is_correct = (user_letter == correct_letter and user_letter != "?")
        if is_correct:
            recalculated_score += 1
        
        options_metadata = []
        for idx, opt_text in enumerate(q.get('options', [])):
            label = labels[idx] if idx < len(labels) else str(idx + 1)
            css_class = "secondary"
            icon = ""
            
            if label == correct_letter:
                css_class = "success"
                icon = "check"
            elif label == user_letter and not is_correct:
                css_class = "danger"
                icon = "times"
                
            options_metadata.append({
                'label': label,
                'text': opt_text,
                'css_class': css_class,
                'icon': icon
            })

        # AI Review Engine: Prioritize pre-saved explanation
        explanation = q.get('explanation')
        
        if not explanation or not is_correct:
            # Trigger real-time diagnostic if missing or for misses
            prompt = (
                f"The student missed this NEET question: {q.get('question_text')}. "
                f"They chose {user_choice}, but the correct answer is {correct_answer}. "
                "Provide a 2-line explanation based on NCERT."
            )
            try:
                # Use cached or AI-provided if possible, but force for misses for premium polish
                if not explanation:
                    completion = client.chat.completions.create(
                        model="llama-3.1-8b-instant",
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=100
                    )
                    explanation = completion.choices[0].message.content.strip()
            except:
                explanation = f"Review NCERT Chapter {test.subject.name if test.subject else 'Biology'} for critical diagnostic context."
        
        processed_results.append({
            'index': i + 1,
            'question_text': q.get('question_text'),
            'is_correct': is_correct,
            'options': options_metadata,
            'explanation': explanation,
            'subject': q.get('subject', 'General'),
            'chapter': q.get('chapter', 'General')
        })

    distinct_subjects = set(item['subject'] for item in processed_results if item['subject'] != 'General')
    groupBy = 'chapter' if len(distinct_subjects) <= 1 else 'subject'
    
    analytics_map = {}
    total_q = len(processed_results)
    
    for item in processed_results:
        key = item[groupBy]
        if key not in analytics_map:
            analytics_map[key] = {'total': 0, 'correct': 0}
        analytics_map[key]['total'] += 1
        if item['is_correct']:
            analytics_map[key]['correct'] += 1
            
    analytics_summary = []
    strongest = {"name": None, "acc": -1}
    weakest = {"name": None, "acc": 101}
    
    for key, stats in analytics_map.items():
        acc = (stats['correct'] / stats['total']) * 100 if stats['total'] > 0 else 0
        weight = (stats['total'] / total_q) * 100 if total_q > 0 else 0
        
        if acc > 75: perf_class, css = "Strong", "success"
        elif acc >= 50: perf_class, css = "Moderate", "warning text-dark"
        else: perf_class, css = "Weak", "danger"
            
        if acc > strongest['acc']: strongest = {"name": key, "acc": acc}
        if acc < weakest['acc']: weakest = {"name": key, "acc": acc}
            
        analytics_summary.append({
            'name': key,
            'accuracy': round(acc, 1),
            'weightage': round(weight, 1),
            'correct': stats['correct'],
            'total': stats['total'],
            'classification': perf_class,
            'css_color': css
        })
        
    insight_msg = f"Your strongest area is {strongest['name']} ({round(strongest['acc'], 1)}%). Focus intensely on your weakest area: {weakest['name']} ({round(weakest['acc'], 1)}%)." if len(analytics_summary) > 1 else ("Excellent mastery!" if strongest['acc'] > 75 else "Foundational review required.")

    context = {
        'test': test,
        'recalculated_score': recalculated_score,
        'results': processed_results,
        'score_percentage': round((recalculated_score / test.total_questions) * 100, 1) if test.total_questions > 0 else 0,
        'analytics_mode': 'Chapter-Wise' if groupBy == 'chapter' else 'Subject-Wise',
        'analytics_summary': analytics_summary,
        'insight_msg': insight_msg
    }
    return render(request, 'registration/result_detail.html' if 'registration' in request.path else 'quiz/result.html', context)

@login_required
@require_GET
def student_dashboard_data(request):
    """Aggregates TestResults for the Performance Analytics dashboard."""
    user_results = TestResult.objects.filter(user=request.user) \
        .values('subject__name') \
        .annotate(
            avg_score=Avg(ExpressionWrapper(F('score') * 100.0 / F('total_questions'), output_field=FloatField())),
            total_attempted=Sum('total_questions')
        )

    result_map = {r['subject__name']: r for r in user_results}
    labels = ['Physics', 'Chemistry', 'Biology']
    average_scores = []
    total_attempts = []

    for label in labels:
        if label in result_map:
            average_scores.append(round(result_map[label]['avg_score'] or 0, 2))
            total_attempts.append(result_map[label]['total_attempted'] or 0)
        else:
            average_scores.append(0)
            total_attempts.append(0)

    dataset = {
        "labels": labels,
        "datasets": [
            {
                "label": "Average Score (%)",
                "data": average_scores,
                "backgroundColor": "rgba(15, 23, 42, 0.1)",
                "borderColor": "rgba(15, 23, 42, 1)",
                "borderWidth": 2,
                "fill": True,
                "pointBackgroundColor": "rgba(15, 23, 42, 1)"
            },
            {
                "label": "Total Questions",
                "data": total_attempts,
                "backgroundColor": "rgba(59, 130, 246, 0.1)",
                "borderColor": "rgba(59, 130, 246, 1)",
                "borderWidth": 2,
                "fill": True,
                "pointBackgroundColor": "rgba(59, 130, 246, 1)"
            }
        ]
    }
    return JsonResponse(dataset, status=200)

@csrf_exempt
@login_required
@require_POST
def chatbot_assistant(request):
    """Socratic AI Chatbot utilizing Groq."""
    try:
        data = json.loads(request.body)
        user_prompt = data.get('prompt', '')
        system_msg = "You are a Socratic tutor for NEET/JEE. Use leading questions."
        completion = client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[{"role": "system", "content": system_msg}, {"role": "user", "content": user_prompt}],
            temperature=0.6
        )
        return JsonResponse({"reply": completion.choices[0].message.content})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)

def get_user_rank(user):
    """Calculates user rank based on percentile accuracy."""
    user_results = TestResult.objects.filter(user=user)
    total_tests = user_results.count()
    if total_tests == 0: return "Aspirant"
    
    all_users_stats = TestResult.objects.values('user').annotate(
        user_avg=Avg(ExpressionWrapper(F('score') * 100.0 / F('total_questions'), output_field=FloatField()))
    ).order_by('-user_avg')
    
    user_avg = user_results.aggregate(
        avg=Avg(ExpressionWrapper(F('score') * 100.0 / F('total_questions'), output_field=FloatField()))
    )['avg']
    
    better_than = 0
    total_active_users = all_users_stats.count()
    for stat in all_users_stats:
        if user_avg >= (stat['user_avg'] or 0):
            better_than += 1
    
    percentile = (better_than / total_active_users) * 100
    if percentile >= 95: return "Elite Scholar"
    elif percentile >= 85: return "Expert Aspirant"
    elif percentile >= 70: return "Advanced Learner"
    elif percentile >= 50: return "Competent Aspirant"
    else: return "Beginner"

@login_required
def dashboard_view(request):
    """Renders the dashboard UI with stats and recent activity."""
    user_results = TestResult.objects.filter(user=request.user).order_by('-date_taken')
    total_tests = user_results.count()
    
    # Calculate average accuracy
    avg_accuracy = 0
    if total_tests > 0:
        valid_results = user_results.filter(total_questions__gt=0)
        if valid_results.exists():
            total_acc = sum([(r.score / r.total_questions) * 100 for r in valid_results])
            avg_accuracy = round(total_acc / valid_results.count(), 1)

    # Mock Daily Target (3 tests/day)
    today = timezone.now().date()
    tests_today = user_results.filter(date_taken__date=today).count()
    daily_target_percent = min(int((tests_today / 3) * 100), 100)

    context = {
        'total_tests': total_tests,
        'avg_accuracy': avg_accuracy,
        'recent_activity': user_results[:5],
        'daily_target_percent': daily_target_percent,
        'tests_today': tests_today,
        'rank': get_user_rank(request.user)
    }
    return render(request, 'quiz/dashboard.html', context)

@login_required
def profile_view(request):
    """Renders the user profile with rank and details."""
    user_results = TestResult.objects.filter(user=request.user)
    total_tests = user_results.count()
    context = {
        'total_tests': total_tests,
        'rank': get_user_rank(request.user),
        'user': request.user
    }
    return render(request, 'quiz/profile.html', context)

@login_required
def edit_profile(request):
    """Allows user to edit their profile details."""
    from .models import UserProfile
    from .forms import UserProfileForm
    try:
        profile = request.user.profile
    except UserProfile.DoesNotExist:
        profile = UserProfile.objects.create(user=request.user)

    if request.method == 'POST':
        user_form = UserEditForm(request.POST, instance=request.user)
        profile_form = UserProfileForm(request.POST, instance=profile)
        if user_form.is_valid() and profile_form.is_valid():
            user_form.save()
            profile_form.save()
            messages.success(request, 'Your profile was successfully updated!')
            return redirect('profile')
    else:
        user_form = UserEditForm(instance=request.user)
        profile_form = UserProfileForm(instance=profile)
    return render(request, 'quiz/edit_profile.html', {'form': user_form, 'profile_form': profile_form})

@login_required
def quiz_view(request):
    """Renders the searchable chapter selection UI."""
    subjects = Subject.objects.prefetch_related('chapters').all()
    return render(request, 'quiz/quiz.html', {'subjects': subjects})

from django.contrib.auth.views import LoginView

class CustomLoginView(LoginView):
    template_name = 'registration/login.html'
    extra_context = {'hide_sidebar': True}
    
    def get_success_url(self):
        if self.request.user.is_staff:
            return '/admin-dashboard/'
        return super().get_success_url()

def admin_login_view(request):
    """Secure login strictly for staff/admin personnel."""
    if request.user.is_authenticated and request.user.is_staff:
        return redirect('admin_dashboard')
        
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            if user.is_staff or user.is_superuser:
                login(request, user)
                return redirect('admin_dashboard')
            else:
                messages.error(request, "Access Denied. You do not have administrative privileges.")
    else:
        form = AuthenticationForm()
        
    return render(request, 'quiz/admin_login.html', {'form': form, 'hide_sidebar': True})

@login_required
def admin_dashboard(request):
    """Custom Administrative Dashboard summarizing platform usage."""
    if not request.user.is_staff:
        return redirect('dashboard')
        
    total_users = User.objects.count()
    total_tests = TestResult.objects.count()
    total_questions_solved = TestResult.objects.aggregate(Sum('total_questions'))['total_questions__sum'] or 0
    
    global_results = TestResult.objects.aggregate(
        avg_score=Avg(ExpressionWrapper(F('score') * 100.0 / F('total_questions'), output_field=FloatField()))
    )
    global_accuracy = round(global_results['avg_score'] or 0, 1)

    recent_tests = TestResult.objects.select_related('user', 'subject').order_by('-date_taken')[:10]
    recent_users = User.objects.order_by('-date_joined')[:5]
    recent_logs = QuestionLog.objects.select_related('user', 'subject').order_by('-date_asked')[:15]

    context = {
        'hide_sidebar': True,
        'total_users': total_users,
        'total_tests': total_tests,
        'total_questions_solved': total_questions_solved,
        'global_accuracy': global_accuracy,
        'recent_tests': recent_tests,
        'recent_users': recent_users,
        'recent_logs': recent_logs,
    }
    return render(request, 'quiz/admin_dashboard.html', context)

def signup_view(request):
    """Student registration with NeetPrime session initialization."""
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, "Welcome to NeetPrime! Your diagnostic journey begins.")
            return redirect('dashboard')
    else:
        form = UserCreationForm()
    return render(request, 'registration/signup.html', {'form': form})
