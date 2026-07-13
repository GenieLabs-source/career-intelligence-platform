from .planner import PlannerAgent
from .mentor import MentorAgent
from .research import ResearchAgent
from .execution import ExecutionAgent
from .critic import CriticAgent
from .simulation import SimulationAgent
from .behavioral_intelligence import BehavioralIntelligenceAgent
from .prediction import PredictionAgent
from .career_forecasting import CareerForecastingAgent
from .bullet_improver import BulletImproverAgent
from .achievement_verifier import AchievementVerifierAgent
from .salary_intelligence import SalaryIntelligenceAgent
from .interview_prep import InterviewPrepAgent
from .rejection_analysis import RejectionAnalysisAgent
from .alternate_path import AlternatePathAgent
from .job_match_11d import JobMatch11DAgent
from .job_query_generator import JobQueryGeneratorAgent

AGENT_REGISTRY = {
    "planner":                PlannerAgent,
    "mentor":                 MentorAgent,
    "research":               ResearchAgent,
    "execution":              ExecutionAgent,
    "critic":                 CriticAgent,
    "simulation":             SimulationAgent,
    "behavioral_intelligence":BehavioralIntelligenceAgent,
    "prediction":             PredictionAgent,
    "career_forecasting":     CareerForecastingAgent,
    "bullet_improver":        BulletImproverAgent,
    "achievement_verifier":   AchievementVerifierAgent,
    "salary_intelligence":    SalaryIntelligenceAgent,
    "interview_prep_agent":   InterviewPrepAgent,
    "rejection_analysis_agent": RejectionAnalysisAgent,
    "alternate_path_agent":   AlternatePathAgent,
    "job_match_11d":          JobMatch11DAgent,
    "job_query_generator":    JobQueryGeneratorAgent,
}
