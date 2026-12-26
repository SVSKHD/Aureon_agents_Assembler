"""The Learning catalog (docs/51-learning.md): technologies a course can be created for.

This is a taxonomy, not content. No technology here has lessons until a course for it is
generated, validated and approved by the person (app/learning/courses.py); the app shows "no
course yet" and offers Create course. `run` says where exercise code can really be executed:

    javascript  in the app's sandboxed frame (opaque origin, no network): runnable and checked
    none        not executable here yet: concept checks, recall and worked examples only

Levels: every technology can have a course at each of LEVELS.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Run = Literal["javascript", "typescript", "none"]
LEVELS = ("beginner", "intermediate", "advanced", "expert")


@dataclass(frozen=True, slots=True)
class Tech:
    id: str
    name: str
    category: str
    run: Run = "none"
    docs: str = ""


CATEGORIES: dict[str, str] = {
    "programming": "Programming languages",
    "frontend": "Frontend",
    "backend": "Backend",
    "databases": "Databases",
    "ai": "AI",
    "ml": "Machine learning",
    "genai": "Generative AI",
    "agents": "Agents and MCP",
    "security": "Cybersecurity",
    "cloud": "Cloud",
    "devops": "DevOps",
    "mobile": "Mobile development",
    "graphics": "Graphics",
    "electronics": "Electronics",
    "cs": "Computer science",
    "math": "Mathematics",
    "data": "Data engineering",
    "architecture": "Software architecture",
}

_T = Tech
TECHS: tuple[Tech, ...] = (
    # programming
    _T("javascript", "JavaScript", "programming", "javascript", "https://developer.mozilla.org/en-US/docs/Web/JavaScript"),
    _T("typescript", "TypeScript", "programming", "typescript", "https://www.typescriptlang.org/docs/"),
    _T("python", "Python", "programming", "none", "https://docs.python.org/3/"),
    _T("java", "Java", "programming", "none", "https://docs.oracle.com/en/java/"),
    _T("c", "C", "programming", "none", "https://en.cppreference.com/w/c"),
    _T("cpp", "C++", "programming", "none", "https://en.cppreference.com/w/cpp"),
    _T("csharp", "C#", "programming", "none", "https://learn.microsoft.com/dotnet/csharp/"),
    _T("go", "Go", "programming", "none", "https://go.dev/doc/"),
    _T("rust", "Rust", "programming", "none", "https://doc.rust-lang.org/book/"),
    _T("kotlin", "Kotlin", "programming", "none", "https://kotlinlang.org/docs/"),
    _T("swift", "Swift", "programming", "none", "https://www.swift.org/documentation/"),
    _T("php", "PHP", "programming", "none", "https://www.php.net/docs.php"),
    _T("ruby", "Ruby", "programming", "none", "https://www.ruby-lang.org/en/documentation/"),
    _T("bash", "Bash and shell", "programming", "none", "https://www.gnu.org/software/bash/manual/"),
    # frontend
    _T("html", "HTML", "frontend", "none", "https://developer.mozilla.org/en-US/docs/Web/HTML"),
    _T("css", "CSS", "frontend", "none", "https://developer.mozilla.org/en-US/docs/Web/CSS"),
    _T("react", "React", "frontend", "none", "https://react.dev/learn"),
    _T("vue", "Vue", "frontend", "none", "https://vuejs.org/guide/"),
    _T("angular", "Angular", "frontend", "none", "https://angular.dev/overview"),
    _T("svelte", "Svelte", "frontend", "none", "https://svelte.dev/docs"),
    _T("nextjs", "Next.js", "frontend", "none", "https://nextjs.org/docs"),
    _T("tailwind", "Tailwind CSS", "frontend", "none", "https://tailwindcss.com/docs"),
    _T("web-accessibility", "Web accessibility", "frontend", "none", "https://www.w3.org/WAI/standards-guidelines/wcag/"),
    _T("web-performance", "Web performance", "frontend", "none", "https://web.dev/learn/performance"),
    # backend
    _T("nodejs", "Node.js", "backend", "none", "https://nodejs.org/docs/latest/api/"),
    _T("fastapi", "FastAPI", "backend", "none", "https://fastapi.tiangolo.com/"),
    _T("django", "Django", "backend", "none", "https://docs.djangoproject.com/"),
    _T("spring", "Spring Boot", "backend", "none", "https://docs.spring.io/spring-boot/"),
    _T("dotnet", "ASP.NET Core", "backend", "none", "https://learn.microsoft.com/aspnet/core/"),
    _T("rest-apis", "REST API design", "backend", "none", "https://www.rfc-editor.org/rfc/rfc9110"),
    _T("graphql", "GraphQL", "backend", "none", "https://graphql.org/learn/"),
    _T("networking", "Networking and HTTP", "backend", "none", "https://developer.mozilla.org/en-US/docs/Web/HTTP"),
    # databases
    _T("sql", "SQL", "databases", "none", "https://www.postgresql.org/docs/current/sql.html"),
    _T("postgresql", "PostgreSQL", "databases", "none", "https://www.postgresql.org/docs/"),
    _T("mysql", "MySQL", "databases", "none", "https://dev.mysql.com/doc/"),
    _T("mongodb", "MongoDB", "databases", "none", "https://www.mongodb.com/docs/"),
    _T("redis", "Redis", "databases", "none", "https://redis.io/docs/"),
    _T("sqlite", "SQLite", "databases", "none", "https://www.sqlite.org/docs.html"),
    _T("elasticsearch", "Elasticsearch", "databases", "none", "https://www.elastic.co/guide/"),
    # ai / ml / genai / agents
    _T("ai-fundamentals", "AI fundamentals", "ai", "none"),
    _T("ai-engineering", "AI engineering", "ai", "none"),
    _T("prompt-engineering", "Prompt engineering", "genai", "none", "https://docs.anthropic.com/"),
    _T("llms", "Large language models", "genai", "none"),
    _T("rag", "Retrieval-augmented generation", "genai", "none"),
    _T("embeddings", "Embeddings and vector search", "genai", "none"),
    _T("fine-tuning", "Fine-tuning", "genai", "none"),
    _T("diffusion", "Image generation (diffusion)", "genai", "none"),
    _T("ml-fundamentals", "Machine learning fundamentals", "ml", "none", "https://scikit-learn.org/stable/user_guide.html"),
    _T("deep-learning", "Deep learning", "ml", "none"),
    _T("pytorch", "PyTorch", "ml", "none", "https://pytorch.org/docs/stable/"),
    _T("tensorflow", "TensorFlow", "ml", "none", "https://www.tensorflow.org/learn"),
    _T("numpy", "NumPy", "ml", "none", "https://numpy.org/doc/"),
    _T("pandas", "pandas", "ml", "none", "https://pandas.pydata.org/docs/"),
    _T("mlops", "MLOps", "ml", "none"),
    _T("ai-agents", "AI agents", "agents", "none"),
    _T("mcp", "Model Context Protocol (MCP)", "agents", "none", "https://modelcontextprotocol.io/"),
    _T("tool-use", "Tool use and function calling", "agents", "none"),
    _T("multi-agent", "Multi-agent systems", "agents", "none"),
    # security
    _T("security-fundamentals", "Security fundamentals", "security", "none"),
    _T("web-security", "Web application security", "security", "none", "https://owasp.org/www-project-top-ten/"),
    _T("cryptography", "Cryptography", "security", "none"),
    _T("network-security", "Network security", "security", "none"),
    _T("auth", "Authentication and authorization", "security", "none"),
    _T("pentesting", "Penetration testing (authorised)", "security", "none"),
    # cloud / devops
    _T("aws", "AWS", "cloud", "none", "https://docs.aws.amazon.com/"),
    _T("gcp", "Google Cloud", "cloud", "none", "https://cloud.google.com/docs"),
    _T("azure", "Azure", "cloud", "none", "https://learn.microsoft.com/azure/"),
    _T("serverless", "Serverless", "cloud", "none"),
    _T("linux", "Linux", "devops", "none", "https://www.kernel.org/doc/html/latest/"),
    _T("git", "Git", "devops", "none", "https://git-scm.com/doc"),
    _T("docker", "Docker", "devops", "none", "https://docs.docker.com/"),
    _T("kubernetes", "Kubernetes", "devops", "none", "https://kubernetes.io/docs/"),
    _T("jenkins", "Jenkins", "devops", "none", "https://www.jenkins.io/doc/"),
    _T("github-actions", "GitHub Actions", "devops", "none", "https://docs.github.com/actions"),
    _T("terraform", "Terraform", "devops", "none", "https://developer.hashicorp.com/terraform/docs"),
    _T("observability", "Observability", "devops", "none"),
    # mobile
    _T("android", "Android", "mobile", "none", "https://developer.android.com/docs"),
    _T("ios", "iOS (SwiftUI)", "mobile", "none", "https://developer.apple.com/documentation/swiftui"),
    _T("react-native", "React Native", "mobile", "none", "https://reactnative.dev/docs/getting-started"),
    _T("flutter", "Flutter", "mobile", "none", "https://docs.flutter.dev/"),
    # graphics
    _T("webgl", "WebGL", "graphics", "none", "https://developer.mozilla.org/en-US/docs/Web/API/WebGL_API"),
    _T("threejs", "three.js", "graphics", "none", "https://threejs.org/docs/"),
    _T("shaders", "Shaders (GLSL)", "graphics", "none"),
    _T("canvas", "Canvas 2D", "graphics", "none", "https://developer.mozilla.org/en-US/docs/Web/API/Canvas_API"),
    _T("blender", "Blender", "graphics", "none", "https://docs.blender.org/manual/en/latest/"),
    # electronics
    _T("electronics-basics", "Electronics basics", "electronics", "none"),
    _T("arduino", "Arduino", "electronics", "none", "https://docs.arduino.cc/"),
    _T("raspberry-pi", "Raspberry Pi", "electronics", "none", "https://www.raspberrypi.com/documentation/"),
    _T("embedded", "Embedded systems", "electronics", "none"),
    # computer science
    _T("algorithms", "Algorithms", "cs", "none"),
    _T("data-structures", "Data structures", "cs", "none"),
    _T("operating-systems", "Operating systems", "cs", "none"),
    _T("compilers", "Compilers", "cs", "none"),
    _T("distributed-systems", "Distributed systems", "cs", "none"),
    _T("concurrency", "Concurrency", "cs", "none"),
    # math
    _T("discrete-math", "Discrete mathematics", "math", "none"),
    _T("linear-algebra", "Linear algebra", "math", "none"),
    _T("calculus", "Calculus", "math", "none"),
    _T("probability", "Probability and statistics", "math", "none"),
    # data engineering
    _T("data-modeling", "Data modelling", "data", "none"),
    _T("etl", "ETL and pipelines", "data", "none"),
    _T("spark", "Apache Spark", "data", "none", "https://spark.apache.org/docs/latest/"),
    _T("kafka", "Apache Kafka", "data", "none", "https://kafka.apache.org/documentation/"),
    _T("airflow", "Apache Airflow", "data", "none", "https://airflow.apache.org/docs/"),
    _T("dbt", "dbt", "data", "none", "https://docs.getdbt.com/"),
    # architecture
    _T("system-design", "System design", "architecture", "none"),
    _T("design-patterns", "Design patterns", "architecture", "none"),
    _T("microservices", "Microservices", "architecture", "none"),
    _T("event-driven", "Event-driven architecture", "architecture", "none"),
    _T("ddd", "Domain-driven design", "architecture", "none"),
    _T("clean-architecture", "Clean architecture", "architecture", "none"),
)  # fmt: skip

BY_ID: dict[str, Tech] = {t.id: t for t in TECHS}
assert len(BY_ID) == len(TECHS), "duplicate technology id"
assert all(t.category in CATEGORIES for t in TECHS)


def get(tech_id: str) -> Tech | None:
    return BY_ID.get(tech_id)


def as_list() -> list[dict[str, object]]:
    return [
        {"id": t.id, "name": t.name, "category": t.category, "run": t.run, "docs": t.docs or None}
        for t in TECHS
    ]
