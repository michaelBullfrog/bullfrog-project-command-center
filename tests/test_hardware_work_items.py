import unittest

import main


class HardwareWorkItemTemplateTests(unittest.TestCase):
    def test_hardware_ordering_and_tracking_are_separate_tickets(self):
        for project_type in (
            "Webex Calling",
            "Webex Calling + E-Fax",
            "Meraki",
            "Network",
        ):
            with self.subTest(project_type=project_type):
                items = main.WORK_ITEM_TEMPLATES[project_type]
                by_name = {item["name"]: item for item in items}

                self.assertNotIn("Order and Track Hardware", by_name)
                self.assertEqual(by_name["Order Hardware"]["item_type"], "Ticket")
                self.assertEqual(by_name["Order Hardware"]["owner"], "sales")
                self.assertEqual(by_name["Track Hardware Shipment"]["item_type"], "Ticket")
                self.assertEqual(by_name["Track Hardware Shipment"]["owner"], "csm")
                self.assertEqual(
                    by_name["Track Hardware Shipment"]["phase"],
                    by_name["Order Hardware"]["phase"],
                )

    def test_calling_fd_ticket_is_seeded_once_and_assigned_to_technician(self):
        from sqlalchemy import create_engine,select
        from sqlalchemy.orm import Session
        from database import Base
        from models import Project,ProjectWorkItem
        engine=create_engine('sqlite:///:memory:');Base.metadata.create_all(engine)
        with Session(engine) as db:
            for kind in ('Webex Calling','Webex Calling + E-Fax'):
                p=Project(customer='Synthetic',customer_id='100',project_name='Calling test',project_type=kind,engineer='Zach',technical_manager='Chad')
                db.add(p);db.flush()
                main.add_project_work_items(db,p);db.flush();main.add_project_work_items(db,p);db.flush()
                items=db.scalars(select(ProjectWorkItem).where(ProjectWorkItem.project_id==p.id,ProjectWorkItem.name=='Submit to FD')).all()
                self.assertEqual(len(items),1)
                item=items[0]
                self.assertEqual((item.phase_name,item.item_type,item.owner_role,item.assignee_name),('Planning & Handoff','Ticket','engineer','Zach'))
                payload=main.revio_work_ticket_payload(p,item)
                self.assertEqual(payload['techsAssociated'][0]['globalUserId'],main.PSA_USERS['Zach'])
                self.assertIsNone(item.estimated_hours)
                p.engineer=None
                with self.assertRaises(RuntimeError):main.revio_work_ticket_payload(p,item)
        engine.dispose()
        self.assertFalse(any(x['name']=='Submit to FD' for x in main.WORK_ITEM_TEMPLATES['Webex Contact Center']))


if __name__ == "__main__":
    unittest.main()

