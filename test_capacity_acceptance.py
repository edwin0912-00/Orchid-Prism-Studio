import unittest

from capacity import Capacity, fanout_plan


class CapacityAcceptance(unittest.TestCase):
    def test_unhashable_task_members_raise_value_error(self):
        for task in [
            {'id':'task','dependencies':[{'bad':'value'}],'resources':[]},
            {'id':'task','dependencies':[],'resources':[{'bad':'value'}]},
        ]:
            with self.assertRaises(ValueError):Capacity([task])

    def test_fanout_can_use_later_independent_tasks_not_only_first_100(self):
        tasks=[{'id':f'blocked{i}','dependencies':['root'],'resources':[]} for i in range(10)]
        tasks.append({'id':'root','dependencies':[],'resources':[]})
        tasks += [{'id':f'free{i}','dependencies':[],'resources':[]} for i in range(100)]
        plan=fanout_plan(tasks,slots=100)
        self.assertTrue(plan['declared'])

    def test_fanout_rejects_slots_beyond_100(self):
        with self.assertRaises(ValueError):fanout_plan([],slots=101)


if __name__=='__main__':unittest.main()
