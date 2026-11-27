"""Static wording and course tables for the synthetic documents (all fictional)."""

DEG_AR = {
    "Bachelor of Engineering": "بكالوريوس الهندسة", "Bachelor of Arts": "بكالوريوس الآداب",
    "Master of Science": "ماجستير العلوم", "Bachelor of Science": "بكالوريوس العلوم",
    "Bachelor of Business Administration": "بكالوريوس إدارة الأعمال",
    "Master of Business Administration": "ماجستير إدارة الأعمال", "B.Com": "بكالوريوس التجارة",
    "B.Tech": "بكالوريوس التكنولوجيا", "M.Sc.": "ماجستير العلوم", "MBA": "ماجستير إدارة الأعمال",
    "MS": "ماجستير العلوم", "BS": "بكالوريوس العلوم", "MSc": "ماجستير العلوم",
    "BA (Hons)": "بكالوريوس الآداب (مرتبة الشرف)", "LLB (Hons)": "بكالوريوس القانون (مرتبة الشرف)",
    "Bachelor of Science in Nursing": "بكالوريوس العلوم في التمريض",
}
MAJOR_AR = {
    "Civil Engineering": "الهندسة المدنية", "Mechanical Engineering": "الهندسة الميكانيكية",
    "Business Administration": "إدارة الأعمال", "Architecture": "العمارة", "Economics": "الاقتصاد",
    "Electrical Engineering": "الهندسة الكهربائية", "Computer Science": "علوم الحاسوب",
    "Pharmacy": "الصيدلة", "Accounting": "المحاسبة", "English Literature": "الأدب الإنجليزي",
    "Finance": "المالية", "Information Technology": "تقنية المعلومات",
}
MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
             "October", "November", "December"]
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر",
             "نوفمبر", "ديسمبر"]

# a few unrelated fictional names for the name_mismatch cases (EN, AR)
OTHER_NAMES = [("Tariq Bakr", "طارق بكر"), ("Huda Samaha", "هدى سماحة"), ("Nadia Fenwick", "ناديا فينويك"),
               ("Rohan Desai", "روهان ديساي"), ("Yasmin Odeh", "ياسمين عودة"), ("Marco Villanueva", "ماركو فيلانويفا"),
               ("Selim Okafor", "سليم أوكافور"), ("Dina Haroun", "دينا هارون")]

# general + per-major course catalogue: (en, ar)
GENERAL = [("Academic Writing", "الكتابة الأكاديمية"), ("Calculus I", "التفاضل والتكامل 1"),
           ("Statistics", "الإحصاء"), ("Research Methods", "مناهج البحث"),
           ("Professional Ethics", "أخلاقيات المهنة"), ("Introduction to Computing", "مدخل إلى الحاسوب"),
           ("Communication Skills", "مهارات الاتصال"), ("Critical Thinking", "التفكير النقدي"),
           ("Environmental Studies", "الدراسات البيئية"), ("Entrepreneurship", "ريادة الأعمال")]
SPECIFIC = {
    "Civil Engineering": [("Statics", "الاستاتيكا"), ("Structural Analysis", "التحليل الإنشائي"), ("Soil Mechanics", "ميكانيكا التربة"),
                          ("Fluid Mechanics", "ميكانيكا الموائع"), ("Concrete Design", "تصميم الخرسانة"), ("Surveying", "المساحة"),
                          ("Highway Engineering", "هندسة الطرق"), ("Construction Management", "إدارة التشييد")],
    "Mechanical Engineering": [("Thermodynamics", "الديناميكا الحرارية"), ("Machine Design", "تصميم الآلات"), ("Heat Transfer", "انتقال الحرارة"),
                               ("Dynamics", "الديناميكا"), ("Materials Science", "علم المواد"), ("Fluid Mechanics", "ميكانيكا الموائع"),
                               ("Manufacturing Processes", "عمليات التصنيع"), ("Control Systems", "أنظمة التحكم")],
    "Electrical Engineering": [("Circuit Analysis", "تحليل الدوائر"), ("Electromagnetics", "الكهرومغناطيسية"), ("Digital Logic", "المنطق الرقمي"),
                               ("Signals and Systems", "الإشارات والأنظمة"), ("Power Systems", "أنظمة القدرة"), ("Electronics", "الإلكترونيات"),
                               ("Control Systems", "أنظمة التحكم"), ("Microprocessors", "المعالجات الدقيقة")],
    "Business Administration": [("Principles of Management", "مبادئ الإدارة"), ("Marketing", "التسويق"), ("Organizational Behaviour", "السلوك التنظيمي"),
                                ("Operations Management", "إدارة العمليات"), ("Business Law", "قانون الأعمال"), ("Human Resources", "إدارة الموارد البشرية"),
                                ("Strategic Management", "الإدارة الاستراتيجية"), ("Managerial Accounting", "المحاسبة الإدارية")],
    "Architecture": [("Design Studio I", "ورشة التصميم 1"), ("History of Architecture", "تاريخ العمارة"), ("Building Construction", "تقنيات البناء"),
                     ("Architectural Drawing", "الرسم المعماري"), ("Urban Planning", "التخطيط العمراني"), ("Environmental Design", "التصميم البيئي"),
                     ("Design Studio II", "ورشة التصميم 2"), ("Structures for Architects", "الإنشاءات للمعماريين")],
    "Economics": [("Microeconomics", "الاقتصاد الجزئي"), ("Macroeconomics", "الاقتصاد الكلي"), ("Econometrics", "الاقتصاد القياسي"),
                  ("Development Economics", "اقتصاد التنمية"), ("Public Finance", "المالية العامة"), ("International Trade", "التجارة الدولية"),
                  ("Monetary Economics", "اقتصاد النقود"), ("Game Theory", "نظرية الألعاب")],
    "Computer Science": [("Data Structures", "هياكل البيانات"), ("Algorithms", "الخوارزميات"), ("Operating Systems", "نظم التشغيل"),
                         ("Databases", "قواعد البيانات"), ("Computer Networks", "شبكات الحاسوب"), ("Software Engineering", "هندسة البرمجيات"),
                         ("Artificial Intelligence", "الذكاء الاصطناعي"), ("Discrete Mathematics", "الرياضيات المنفصلة")],
    "Information Technology": [("Network Administration", "إدارة الشبكات"), ("Web Development", "تطوير الويب"), ("Information Security", "أمن المعلومات"),
                               ("Databases", "قواعد البيانات"), ("Systems Analysis", "تحليل النظم"), ("Cloud Computing", "الحوسبة السحابية"),
                               ("IT Project Management", "إدارة مشاريع التقنية"), ("Human-Computer Interaction", "التفاعل بين الإنسان والحاسوب")],
    "Pharmacy": [("Pharmaceutical Chemistry", "الكيمياء الصيدلانية"), ("Pharmacology I", "علم الأدوية 1"), ("Pharmacognosy", "العقاقير"),
                 ("Clinical Pharmacy", "الصيدلة السريرية"), ("Pharmaceutics", "الصيدلانيات"), ("Anatomy and Physiology", "التشريح ووظائف الأعضاء"),
                 ("Pharmacology II", "علم الأدوية 2"), ("Drug Regulation", "تشريعات الدواء")],
    "Accounting": [("Financial Accounting", "المحاسبة المالية"), ("Cost Accounting", "محاسبة التكاليف"), ("Auditing", "التدقيق"),
                   ("Taxation", "الضرائب"), ("Intermediate Accounting", "المحاسبة المتوسطة"), ("Accounting Information Systems", "نظم المعلومات المحاسبية"),
                   ("Business Law", "قانون الأعمال"), ("Advanced Accounting", "المحاسبة المتقدمة")],
    "Finance": [("Corporate Finance", "التمويل المؤسسي"), ("Investments", "الاستثمارات"), ("Financial Markets", "الأسواق المالية"),
                ("Risk Management", "إدارة المخاطر"), ("Banking", "العمل المصرفي"), ("Financial Modelling", "النمذجة المالية"),
                ("Derivatives", "المشتقات المالية"), ("Financial Accounting", "المحاسبة المالية")],
    "English Literature": [("Introduction to Poetry", "مدخل إلى الشعر"), ("The Novel", "الرواية"), ("Shakespeare", "شكسبير"),
                           ("Literary Theory", "النظرية الأدبية"), ("Modern Drama", "الدراما الحديثة"), ("Post-colonial Literature", "أدب ما بعد الاستعمار"),
                           ("Creative Writing", "الكتابة الإبداعية"), ("Linguistics", "علم اللغة")],
}
CODE = {"Civil Engineering": "CVE", "Mechanical Engineering": "MEE", "Electrical Engineering": "ELE", "Business Administration": "BUS",
        "Architecture": "ARC", "Economics": "ECO", "Computer Science": "CSC", "Information Technology": "ITC",
        "Pharmacy": "PHR", "Accounting": "ACC", "Finance": "FIN", "English Literature": "ENL"}
GRADE_PTS = {"A": 4.0, "A-": 3.7, "B+": 3.3, "B": 3.0, "B-": 2.7, "C+": 2.3, "C": 2.0, "D": 1.0}
