import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


INITIAL_SECTIONS = [
    (
        "Professional standards",
        "Our Standard of Conduct",
        "Every Wild Wash employee represents the company. Act professionally, respectfully and honestly with customers, colleagues, suppliers and the public.",
        """- Treat every customer and colleague with courtesy and respect.
- Carry out assigned duties diligently and responsibly.
- Follow instructions from authorized supervisors and management.
- Protect the company's reputation, equipment, property and confidential information.
- Maintain professional behaviour while wearing Wild Wash uniforms or representing the company.
- Take responsibility for mistakes and report problems honestly.""",
    ),
    (
        "Professional standards",
        "Attendance, Punctuality and Work Schedules",
        "Arrive on time, communicate schedule changes and follow attendance procedures.",
        """- Report to work at your assigned time and location.
- Clock in or confirm attendance using the company's approved attendance system.
- If you expect to be late or absent, inform your supervisor as early as possible.
- Absence without communication or authorization is unacceptable.
- Do not abandon an assigned duty, customer location or shift without approval.
- Take breaks at approved times and do not let them interfere with service delivery.
- Obtain authorization before swapping shifts or changing assigned schedules.""",
    ),
    (
        "Professional standards",
        "Uniform, Identification and Personal Presentation",
        "Represent Wild Wash professionally while on duty.",
        """- Wear the approved Wild Wash uniform while on duty, where one has been issued.
- Display company identification when required.
- Keep uniforms clean and presentable and maintain appropriate personal hygiene.
- Do not lend company uniforms or identification to unauthorized persons.
- Do not use company uniforms for personal business or activities that could damage the company's reputation.""",
    ),
    (
        "Customer care",
        "Customer Service and Communication",
        "Every customer must receive professional, timely and respectful service.",
        """- Greet customers politely and communicate clearly.
- Confirm the customer's requested service before starting work.
- Explain delays, unexpected costs or service limitations to the supervisor before making commitments to the customer.
- Never argue with, insult, threaten or intimidate a customer.
- Never make promises on behalf of the company without authorization.
- Report customer complaints to the appropriate supervisor promptly.
- Never disclose a customer's personal information, telephone number, address or service history to unauthorized persons.
- Never request personal favours, money or gifts from customers.
- Do not use customer relationships to solicit private work outside the company.""",
    ),
    (
        "Customer care",
        "Customer Property and Workplace Integrity",
        "Access to customer homes, offices, clothing and belongings is a trust that must never be abused.",
        """- Never steal, take or damage customer property.
- Do not use customer appliances, facilities or belongings without permission.
- Do not search through drawers, cupboards, bags or personal belongings without a legitimate service-related reason and authorization.
- Do not take photographs or videos inside customer premises without permission and a valid work-related reason.
- Do not allow unauthorized individuals into a customer's premises.
- Do not use customer information for personal benefit.
- Do not conceal damage, missing items or mistakes.
- Report lost, damaged or misplaced customer property to a supervisor immediately. Never attempt to conceal an incident.""",
    ),
    (
        "Service procedures",
        "Laundry and Garment Handling",
        "Follow the approved garment-handling process for every laundry order.",
        """- Record and verify garments received from each customer.
- Use the company's approved tagging or identification system.
- Check garment pockets before processing, following the approved lost-property procedure.
- Identify visible stains, tears, missing buttons or existing damage and report them before processing.
- Separate garments according to colour, fabric and care instructions.
- Use only approved detergents, chemicals and washing procedures.
- Do not mix different customers' orders.
- Keep customer garments secure throughout collection, washing, drying, ironing, packaging and delivery.
- Verify each order against its record before releasing it to a customer or rider.
- Report any garment suspected of being damaged during processing immediately.""",
    ),
    (
        "Service procedures",
        "Cleaning and Housekeeping",
        "Complete cleaning work safely, protect customer property and follow the assigned checklist.",
        """- Use the correct cleaning products and equipment for each surface.
- Follow the approved cleaning checklist for the assigned location.
- Protect customer furniture, electronics, flooring and other property.
- Place warning signs where wet floors or other hazards exist.
- Keep cleaning materials organized and safely stored.
- Never mix chemicals unless the manufacturer specifically confirms that the combination is safe.
- Never leave chemicals, sharp objects or electrical equipment in unsafe locations.
- Conduct a final inspection before declaring the job complete.
- Do not leave a job site until the assigned work is complete or a supervisor has authorized your departure.""",
    ),
    (
        "Health and safety",
        "Fumigation and Chemical Safety",
        "Chemical-handling work can put employees, customers and the public at serious risk. Only trained and authorized employees may perform these tasks.",
        """- Use the required personal protective equipment (PPE).
- Use only company-approved chemicals and always follow their labels and handling instructions.
- Store, transport and dispose of chemicals according to approved safety procedures.
- Never mix chemicals without explicit manufacturer approval.
- Keep customers, children, pets and unauthorized persons away from treatment areas as required by product instructions.
- Follow required ventilation and re-entry procedures before allowing anyone back into a treated area.
- Report spills, exposure incidents, suspected poisoning and equipment failures immediately.
- Do not perform a task you have not been trained or authorized to undertake.""",
    ),
    (
        "Service procedures",
        "Moving, Delivery and Installation",
        "Plan each job, handle property carefully and complete the required job checklist.",
        """- Confirm the assigned job and destination before departure.
- Handle customer property carefully and use appropriate lifting techniques and equipment.
- Protect walls, doors, floors, furniture and other property during movement.
- Confirm item condition and quantity using the approved inventory procedure.
- Obtain customer confirmation where required.
- Never use customer equipment or materials for personal purposes.
- Report breakages, missing items, accidents or delays immediately.
- Complete the assigned job checklist before closing the task.
- Only authorized and appropriately licensed employees may operate company vehicles or equipment requiring a licence or special training.""",
    ),
    (
        "Transport and delivery",
        "Riders, Drivers and Company Transport",
        "Drive safely, follow traffic laws and use company transport only for authorized work.",
        """- Hold the appropriate valid licence for the vehicle you operate.
- Observe traffic laws and road-safety requirements and wear the required protective equipment.
- Keep company vehicles and motorcycles clean and in good condition.
- Complete deliveries and confirm collections using the company's approved process and designated system.
- Never carry unauthorized passengers or goods.
- Never use company vehicles for personal errands without authorization.
- Report accidents, breakdowns, theft or vehicle damage immediately.
- Never operate a company vehicle while under the influence of alcohol or drugs.
- Follow the company's vehicle-use and fuel-accountability procedures.""",
    ),
    (
        "Payments and resources",
        "Payments, Cash and Company Transactions",
        "All customer payments and company transactions must follow official Wild Wash payment procedures.",
        """- Direct customers to approved company payment channels.
- Issue or facilitate official payment confirmation where applicable.
- Never divert customer payments into personal accounts or falsify payment, receipt or job completion records.
- Declare and account for cash received on behalf of the company according to company procedure.
- Get appropriate authorization for refunds, discounts and price adjustments.
- Report suspected fraud, suspicious transactions or payment discrepancies immediately.
- Do not conduct unauthorized private transactions using the Wild Wash name, systems or customer relationships.""",
    ),
    (
        "Payments and resources",
        "Company Equipment, Tools and Resources",
        "Use company resources responsibly and protect access to company systems.",
        """- Use company property only for authorized business activities.
- Keep equipment clean, secure and in good working condition.
- Return tools and materials to their designated storage locations after use.
- Report lost, stolen or damaged equipment promptly.
- Do not remove company property from authorized premises without approval.
- Personal use of company phones, vehicles, internet, accounts or equipment requires authorization.
- Do not share company passwords, access codes or account credentials.""",
    ),
    (
        "Privacy and communication",
        "Confidentiality and Data Protection",
        "Employees may access confidential company and customer information while performing their duties.",
        """- Keep customer names, phone numbers, addresses and booking details confidential.
- Use customer information only for legitimate work purposes.
- Never share customer information with friends, family or unauthorized third parties.
- Never copy, sell or use company customer lists for personal business.
- Keep company documents and records secure.
- Use only authorized company systems to store or communicate sensitive work information.
- Report suspected loss, unauthorized access or disclosure of customer information immediately.
- These obligations continue even after an employee leaves Wild Wash.""",
    ),
    (
        "Professional standards",
        "Workplace Behaviour and Discipline",
        "Complaints and disciplinary matters must be reported to management and handled fairly, consistently and in accordance with applicable employment requirements.",
        """- Fighting, harassment, bullying, discrimination or intimidation is unacceptable.
- Theft, fraud, dishonesty or deliberate falsification of records is unacceptable.
- Do not report to work under the influence of alcohol or illegal drugs.
- Do not sleep during working hours without authorization.
- Do not deliberately refuse reasonable and lawful work instructions.
- Do not disclose confidential information without authorization.
- Do not misuse, steal or deliberately damage company or customer property.
- Do not solicit customers for private business using company resources or customer information.
- Do not falsify attendance, job completion or payment records.
- Do not retaliate against employees who report misconduct or safety concerns.""",
    ),
    (
        "Health and safety",
        "Health, Safety and Emergencies",
        "Every employee has a responsibility to maintain a safe working environment.",
        """- Use the required PPE for assigned duties.
- Do not operate machinery or equipment without appropriate training.
- Keep work areas clean and free from unnecessary hazards.
- Report unsafe conditions, injuries and near misses.
- Do not attempt repairs on dangerous equipment unless authorized and qualified.
- Know the emergency procedures for the assigned workplace or job site.
- In an emergency, prioritize human safety and contact the appropriate emergency services where necessary.
- Immediately report any situation that could put a customer, colleague or member of the public at risk.""",
    ),
    (
        "Privacy and communication",
        "Phones, Social Media and Public Communication",
        "Use phones and public channels responsibly while representing Wild Wash.",
        """- Personal phone use must not interfere with assigned duties.
- Do not publish customer photographs, videos, addresses or private information without authorization.
- Do not use company social media accounts without permission.
- Do not make unauthorized statements on behalf of Wild Wash.
- Work-related customer communication must take place through approved channels where required.
- Do not post false or confidential company information online.""",
    ),
    (
        "Integrity and reporting",
        "Reporting Problems and Incidents",
        "Prompt, truthful reporting helps protect customers, colleagues and the company.",
        """- Promptly report customer complaints or disputes.
- Report damage to customer or company property and missing garments, equipment or other belongings.
- Report accidents, injuries and near misses.
- Report suspected theft, fraud or misconduct.
- Report chemical spills or exposure incidents and payment discrepancies.
- Report unauthorized access to customer or company information.
- Report any situation that may affect service quality or customer safety.
- Submit truthful reports through the designated supervisor or official reporting channel.
- Do not conceal incidents or alter records to avoid responsibility.""",
    ),
    (
        "Integrity and reporting",
        "Consequences of Violating Company Rules",
        "Corrective or disciplinary action depends on the nature and seriousness of the incident.",
        """Possible actions may include:
- Informal guidance or coaching.
- Verbal warning.
- Written warning.
- Formal investigation and disciplinary hearing where appropriate.
- Suspension or other lawful interim measures where justified.
- Termination of employment in accordance with applicable employment requirements.

The company will consider the circumstances, evidence, seriousness of the conduct and any relevant employee response before taking disciplinary action. Nothing in this policy removes rights provided by applicable law or an employee's contract.""",
    ),
]


def seed_handbook_entries(apps, schema_editor):
    HandbookEntry = apps.get_model("users", "HandbookEntry")
    for order, (category, title, summary, content) in enumerate(INITIAL_SECTIONS, start=1):
        HandbookEntry.objects.get_or_create(
            category=category,
            title=title,
            defaults={
                "summary": summary,
                "content": content,
                "display_order": order,
                "is_published": True,
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0023_employeehandbookacknowledgement_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="employeehandbookacknowledgement",
            name="handbook_version",
            field=models.CharField(max_length=32),
        ),
        migrations.AddField(
            model_name="employeehandbookacknowledgement",
            name="handbook_snapshot",
            field=models.JSONField(default=list),
        ),
        migrations.CreateModel(
            name="HandbookEntry",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("category", models.CharField(max_length=100)),
                ("title", models.CharField(max_length=200)),
                ("summary", models.CharField(blank=True, max_length=300)),
                ("content", models.TextField()),
                ("display_order", models.PositiveIntegerField(default=0)),
                ("is_published", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="created_handbook_entries", to=settings.AUTH_USER_MODEL)),
                ("updated_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="updated_handbook_entries", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "ordering": ["category", "display_order", "title", "id"],
            },
        ),
        migrations.RunPython(seed_handbook_entries, migrations.RunPython.noop),
    ]
